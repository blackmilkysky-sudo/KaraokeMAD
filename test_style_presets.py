"""Unit tests for style_presets.py (versioned subtitle style presets)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import karaoke
import style_presets


def _sample_project_manifest() -> dict:
    """Build a synthetic ProjectContext.to_dict()-like snapshot with rich song-specific data."""
    return {
        "song_title": "SECRET_SONG_TITLE_青空の向こう",
        "project_dir": r"D:\PrivateSongs\SongA",
        "project_file": r"D:\PrivateSongs\SongA\project.json",
        "source_audio": r"D:\PrivateSongs\SongA\01_original_master.flac",
        "instrumental_audio": r"D:\PrivateSongs\SongA\02_offvocal.wav",
        "vocals_audio": r"D:\PrivateSongs\SongA\03_vocals.wav",
        "chorus_audio": r"D:\PrivateSongs\SongA\04_chorus.wav",
        "lyrics_file": r"D:\PrivateSongs\SongA\lyrics_raw.txt",
        "reference_json": r"D:\PrivateSongs\SongA\refs.json",
        "timed_lrc": r"D:\PrivateSongs\SongA\timed_karaoke.lrc",
        "nicokara_project": r"D:\PrivateSongs\SongA\songA.n3proj",
        "cue_font_file": r"D:\PrivateSongs\SongA\custom.ttf",
        "mad_videos": [r"D:\PrivateSongs\SongA\bg_clip_01.mp4"],
        "mad_work_dir": r"D:\PrivateSongs\SongA\mad_work",
        "mad_project_file": r"D:\PrivateSongs\SongA\mad_work\mad_project.json",
        "export_dir": r"D:\PrivateSongs\SongA\exports",
        "exports": {"karaoke_on": r"D:\PrivateSongs\SongA\exports\final_on.mp4"},
        "audio_sync": {"offset_ms": 120},
        "notes": "内部备注：第 12 行歌词『秘密の言葉』需要调整",
        "extras": {
            "project_id": "proj-uuid-99999",
            "ass_style": {
                "font": "Yu Gothic",
                "size": 76,
                "before": "#f8fafc",
                "after": "#38bdf8",
                "reading": "both",
                # Missing outline, edge, fit -> must fill karaoke.Style defaults
                # Stray song-specific keys -> must be stripped cleanly
                "lyrics_file": "SHOULD_BE_STRIPPED.lrc",
                "project_id": "STRIP_ME_TOO",
            },
            "singer_roles": {
                "version": 1,
                "roles": [
                    {"id": "lead", "name": "主唱", "before": "#ffffff", "after": "#52cdff"},
                    {"id": "second", "name": "第二声部", "before": "#fff4e6", "after": "#ff8a65"},
                    {"id": "chorus", "name": "合唱", "before": "#fffde7", "after": "#ffd54f"},
                ],
                "assignments": {
                    "3": "lead",
                    "7": "second",
                    "12": "chorus",
                },
            },
        },
    }


class TestStylePresets(unittest.TestCase):
    def test_roundtrip_and_karaoke_make_ass_compatibility(self) -> None:
        """Preset JSON round-trip preserves all reusable fields & works with karaoke.make_ass."""
        roles = [
            {"id": "lead", "name": "主唱", "before": "#ffffff", "after": "#52cdff"},
            {"id": "duet", "name": "副唱", "before": "#fce7f3", "after": "#f472b6"},
        ]
        preset = style_presets.build_preset(
            karaoke.Style(
                font="Meiryo",
                size=82,
                outline=5,
                before="#fefefe",
                after="#38bdf8",
                edge="#0f172a",
                fit=False,
                reading="kana",
            ),
            name="星屑蓝白双人模板",
            description="用于双人合唱曲目的清透蓝粉配色",
            singer_roles=roles,
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "[预设] 歌紡ぎ テスト" / "starlight preset.json"
            saved = style_presets.save_preset_file(preset, out_path)
            loaded = style_presets.load_preset_file(out_path)
            self.assertEqual(loaded, saved)
            self.assertEqual(loaded["version"], 1)
            self.assertEqual(loaded["schema"], style_presets.SCHEMA)
            self.assertEqual(loaded["style"]["before"], "#FEFEFE")
            self.assertEqual(loaded["style"]["after"], "#38BDF8")
            self.assertEqual(loaded["style"]["edge"], "#0F172A")
            self.assertEqual(len(loaded["singer_roles"]), 2)

            # Saving to the exact same path again must refuse overwrite
            with self.assertRaises(FileExistsError):
                style_presets.save_preset_file(preset, out_path)

        # Compatibility with karaoke.make_ass on a completely new song
        new_song_lrc = (
            "[00:01.00]空[00:01.50]へ[00:02.20]\n"
            "[00:03.00]歌[00:03.60]う[00:04.20]\n"
        )
        preview = style_presets.preview_import(loaded, font_checker=lambda _: True)
        new_roles = dict(preview["apply_payload"]["new_song_singer_roles"])
        self.assertEqual(new_roles["assignments"], {})
        new_roles["assignments"] = {"1": "lead", "2": "duet"}

        ass_text, _notes = karaoke.make_ass(
            new_song_lrc,
            style=style_presets.style_from_preset(loaded),
            singer_roles=new_roles,
        )
        self.assertIn("Style: Song,Meiryo,82,", ass_text)
        self.assertIn("Style: Singer1,", ass_text)
        self.assertIn("Style: Singer2,", ass_text)

    def test_cross_song_zero_residue_from_project_context(self) -> None:
        """Extracting from ProjectContext.to_dict() keeps style + role palettes with ZERO song residue."""
        manifest = _sample_project_manifest()
        snapshot_before = copy.deepcopy(manifest)

        preset = style_presets.extract_preset_from_project(
            manifest,
            name="跨曲复用样式",
            description="仅保留视觉风格与声部配色",
        )
        # Original manifest untouched
        self.assertEqual(manifest, snapshot_before)

        # Missing style fields filled from karaoke.Style defaults
        defaults = karaoke.Style()
        self.assertEqual(preset["style"]["font"], "Yu Gothic")
        self.assertEqual(preset["style"]["size"], 76)
        self.assertEqual(preset["style"]["outline"], defaults.outline)
        self.assertEqual(preset["style"]["before"], "#F8FAFC")
        self.assertEqual(preset["style"]["after"], "#38BDF8")
        self.assertEqual(preset["style"]["edge"], defaults.edge.upper())
        self.assertEqual(preset["style"]["fit"], defaults.fit)
        self.assertEqual(preset["style"]["reading"], "both")

        # Multi-singer role colors preserved cleanly WITHOUT assignments
        self.assertEqual(len(preset["singer_roles"]), 3)
        self.assertEqual(
            preset["singer_roles"][1],
            {"id": "second", "name": "第二声部", "before": "#FFF4E6", "after": "#FF8A65"},
        )

        # Zero song-specific residue anywhere in serialized preset JSON
        dumped = json.dumps(preset, ensure_ascii=False)
        forbidden_tokens = [
            "SECRET_SONG_TITLE",
            "PrivateSongs",
            "01_original_master.flac",
            "02_offvocal.wav",
            "lyrics_raw.txt",
            "timed_karaoke.lrc",
            "songA.n3proj",
            "bg_clip_01.mp4",
            "mad_project.json",
            "final_on.mp4",
            "秘密の言葉",
            "proj-uuid-99999",
            "SHOULD_BE_STRIPPED",
            "STRIP_ME_TOO",
            "assignments",
        ]
        for token in forbidden_tokens:
            self.assertNotIn(token, dumped, msg=f"Song residue leaked into preset: {token}")

        # Validate passes cleanly on extracted preset
        self.assertEqual(style_presets.validate_preset(preset), preset)

        # Extracting with include_singer_roles=False omits singer_roles
        preset_no_roles = style_presets.extract_preset_from_project(
            manifest, include_singer_roles=False
        )
        self.assertNotIn("singer_roles", preset_no_roles)

        # Inline harmony role ID (reusable, NOT line assignments) survives extract & preview cleanly
        manifest_inline = copy.deepcopy(manifest)
        manifest_inline["extras"]["singer_roles"]["inline_harmony_role"] = "second"
        preset_inline = style_presets.extract_preset_from_project(manifest_inline, name="含括号局部和声")
        self.assertEqual(preset_inline["inline_harmony_role"], "second")
        self.assertNotIn("assignments", json.dumps(preset_inline, ensure_ascii=False))
        prev_inline = style_presets.preview_import(preset_inline, font_checker=lambda _: True)
        self.assertEqual(prev_inline["apply_payload"]["new_song_singer_roles"]["inline_harmony_role"], "second")
        self.assertEqual(prev_inline["apply_payload"]["new_song_singer_roles"]["assignments"], {})

    def test_missing_font_and_diff_preview_without_mutating_settings(self) -> None:
        """preview_import reports missing font warning, field diffs, role diffs, and orphaned lines."""
        preset = style_presets.build_preset(
            {
                "font": "DefinitelyMissingKaraokeFont_XYZ_999",
                "size": 92,
                "outline": 6,
                "before": "#FFFFFF",
                "after": "#FF5599",
                "edge": "#111122",
                "fit": True,
                "reading": "both",
            },
            name="测试缺字体预设",
            singer_roles=[
                {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#FF5599"},
                {"id": "harmony", "name": "和声", "before": "#F3E8FF", "after": "#C084FC"},
            ],
        )
        current_style = {
            "font": "Meiryo",
            "size": 88,
            "outline": 4,
            "before": "#FFFFFF",
            "after": "#52CDFF",
            "edge": "#102445",
            "fit": True,
            "reading": "none",
        }
        current_roles = {
            "version": 1,
            "roles": [
                {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"},
                {"id": "guest", "name": "客串", "before": "#E0F2FE", "after": "#38BDF8"},
            ],
            "assignments": {"5": "lead", "14": "guest"},
        }
        style_before = copy.deepcopy(current_style)
        roles_before = copy.deepcopy(current_roles)

        # Real font lookup for DefinitelyMissingKaraokeFont_XYZ_999 must warn missing_font
        preview = style_presets.preview_import(
            preset,
            current_style=current_style,
            current_singer_roles=current_roles,
        )
        self.assertEqual(current_style, style_before)
        self.assertEqual(current_roles, roles_before)
        self.assertTrue(preview["valid"])
        self.assertFalse(preview["settings_written"])
        self.assertTrue(preview["has_changes"])
        self.assertFalse(preview["compatibility"]["font_available"])

        warn_codes = [w["code"] for w in preview["compatibility"]["warnings"]]
        self.assertIn("missing_font", warn_codes)
        self.assertIn("orphaned_role_assignments", warn_codes)

        self.assertEqual(
            set(preview["changed_fields"]),
            {"font", "size", "outline", "after", "edge", "reading"},
        )
        self.assertEqual([r["id"] for r in preview["role_diff"]["added"]], ["harmony"])
        self.assertEqual([r["id"] for r in preview["role_diff"]["removed"]], ["guest"])
        self.assertEqual([r["id"] for r in preview["role_diff"]["updated"]], ["lead"])
        self.assertEqual(preview["role_diff"]["orphaned_assignment_lines"], ["14"])
        self.assertEqual(preview["apply_payload"]["new_song_singer_roles"]["assignments"], {})

        # With available font checker -> no missing_font warning
        preview_ok = style_presets.preview_import(
            preset,
            current_style=current_style,
            font_checker=lambda _name: True,
        )
        self.assertTrue(preview_ok["compatibility"]["font_available"])
        self.assertNotIn("missing_font", [w["code"] for w in preview_ok["compatibility"]["warnings"]])

    def test_illegal_inputs_and_no_silent_version_downgrade(self) -> None:
        """Invalid colors, out-of-range numbers, residue fields, and unknown versions must raise."""
        base = style_presets.build_preset(karaoke.Style())

        # 1) Unknown / missing / non-int versions MUST NOT silently downgrade
        for bad_ver in (2, 0, 99, -1, "1", True, 1.0):
            bad = copy.deepcopy(base)
            bad["version"] = bad_ver
            with self.assertRaises(style_presets.PresetValidationError) as ctx:
                style_presets.validate_preset(bad)
            self.assertIn(ctx.exception.code, ("unsupported_version", "invalid_version"))

        no_ver = copy.deepcopy(base)
        del no_ver["version"]
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.validate_preset(no_ver)
        self.assertEqual(ctx.exception.code, "missing_version")

        # 2) Bad schema
        bad_schema = copy.deepcopy(base)
        bad_schema["schema"] = "utatsumugi.style_preset.v2"
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.validate_preset(bad_schema)
        self.assertEqual(ctx.exception.code, "unsupported_schema")

        # 3) Bad colors
        for field in ("before", "after", "edge"):
            for bad_color in ("#FFF", "FFFFFF", "#12345G", "#12345678", "", 123456):
                bad = copy.deepcopy(base)
                bad["style"][field] = bad_color
                with self.assertRaises(style_presets.PresetValidationError) as ctx:
                    style_presets.validate_preset(bad)
                self.assertEqual(ctx.exception.code, "invalid_color")

        # 4) Out-of-range size / outline / invalid types
        for bad_size in (23, 129, 0, -10, True, "88", 88.5):
            bad = copy.deepcopy(base)
            bad["style"]["size"] = bad_size
            with self.assertRaises(style_presets.PresetValidationError) as ctx:
                style_presets.validate_preset(bad)
            self.assertEqual(ctx.exception.code, "invalid_range")

        for bad_outline in (-1, 13, False, "4"):
            bad = copy.deepcopy(base)
            bad["style"]["outline"] = bad_outline
            with self.assertRaises(style_presets.PresetValidationError) as ctx:
                style_presets.validate_preset(bad)
            self.assertEqual(ctx.exception.code, "invalid_range")

        # 5) Bad reading / fit / font
        bad_reading = copy.deepcopy(base)
        bad_reading["style"]["reading"] = "furigana"
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.validate_preset(bad_reading)
        self.assertEqual(ctx.exception.code, "invalid_reading")

        bad_fit = copy.deepcopy(base)
        bad_fit["style"]["fit"] = "true"
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.validate_preset(bad_fit)
        self.assertEqual(ctx.exception.code, "invalid_fit")

        for bad_font in ("", "   ", "Meiryo,Bold", "Font{1}", "Font\nNext"):
            bad = copy.deepcopy(base)
            bad["style"]["font"] = bad_font
            with self.assertRaises(style_presets.PresetValidationError) as ctx:
                style_presets.validate_preset(bad)
            self.assertEqual(ctx.exception.code, "invalid_font")

        # 6) Forbidden song residue at top-level or inside singer_roles
        for residue_key in ("assignments", "lyrics_file", "source_audio", "song_title", "project_id"):
            bad = copy.deepcopy(base)
            bad[residue_key] = "leaked_value"
            with self.assertRaises(style_presets.PresetValidationError) as ctx:
                style_presets.validate_preset(bad)
            self.assertEqual(ctx.exception.code, "forbidden_residue")

        bad_roles_dict = copy.deepcopy(base)
        bad_roles_dict["singer_roles"] = {
            "version": 1,
            "roles": [{"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"}],
            "assignments": {"1": "lead"},
        }
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.validate_preset(bad_roles_dict)
        self.assertEqual(ctx.exception.code, "forbidden_residue")

        # 7) Duplicate role IDs & unknown singer_roles version in project extraction
        dup_roles = copy.deepcopy(base)
        dup_roles["singer_roles"] = [
            {"id": "lead", "name": "A", "before": "#FFFFFF", "after": "#52CDFF"},
            {"id": "lead", "name": "B", "before": "#FFFFFF", "after": "#FF0000"},
        ]
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.validate_preset(dup_roles)
        self.assertEqual(ctx.exception.code, "duplicate_role_id")

        bad_proj = _sample_project_manifest()
        bad_proj["extras"]["singer_roles"]["version"] = 2
        with self.assertRaises(style_presets.PresetValidationError) as ctx:
            style_presets.extract_preset_from_project(bad_proj)
        self.assertEqual(ctx.exception.code, "unsupported_version")

    def test_cli_export_validate_preview_and_overwrite_guard(self) -> None:
        """End-to-end CLI verification: --help, export, validate, preview-import, errors, overwrite guard."""
        py_exe = Path(sys.executable)
        script = Path(__file__).resolve().parent / "style_presets.py"

        # --help
        help_res = subprocess.run(
            [str(py_exe), "-X", "utf8", str(script), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("preview-import", help_res.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "[样式] 歌紡ぎ テスト dir"
            work.mkdir(parents=True, exist_ok=True)
            proj_a = work / "song_a_project.json"
            proj_b = work / "song_b_project.json"
            preset_out = work / "exported preset.json"
            preview_out = work / "import preview.json"

            proj_a.write_text(json.dumps(_sample_project_manifest(), ensure_ascii=False), encoding="utf-8")
            proj_b_data = {
                "song_title": "SongB",
                "extras": {
                    "ass_style": {"font": "Meiryo", "size": 88, "reading": "none"},
                },
            }
            proj_b.write_text(json.dumps(proj_b_data, ensure_ascii=False), encoding="utf-8")

            # 1) export
            exp_res = subprocess.run(
                [
                    str(py_exe),
                    "-X",
                    "utf8",
                    str(script),
                    "export",
                    str(proj_a),
                    "--name",
                    "清爽青空双注音",
                    "--output",
                    str(preset_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(exp_res.returncode, 0, msg=exp_res.stderr)
            self.assertIn("[style_presets]", exp_res.stderr)
            exp_json = json.loads(exp_res.stdout)
            self.assertTrue(exp_json["ok"])
            self.assertTrue(preset_out.is_file())
            self.assertNotIn("SECRET_SONG_TITLE", preset_out.read_text(encoding="utf-8"))

            # 2) export overwrite guard
            orig_bytes = preset_out.read_bytes()
            dup_res = subprocess.run(
                [
                    str(py_exe),
                    "-X",
                    "utf8",
                    str(script),
                    "export",
                    str(proj_a),
                    "--output",
                    str(preset_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(dup_res.returncode, 0)
            self.assertEqual(preset_out.read_bytes(), orig_bytes)

            # 3) validate
            val_res = subprocess.run(
                [str(py_exe), "-X", "utf8", str(script), "validate", str(preset_out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(val_res.returncode, 0, msg=val_res.stderr)
            self.assertTrue(json.loads(val_res.stdout)["valid"])

            # 4) validate unknown version -> non-zero exit
            v2_path = work / "future_v2.json"
            v2_payload = json.loads(preset_out.read_text(encoding="utf-8"))
            v2_payload["version"] = 2
            v2_path.write_text(json.dumps(v2_payload, ensure_ascii=False), encoding="utf-8")
            bad_val = subprocess.run(
                [str(py_exe), "-X", "utf8", str(script), "validate", str(v2_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(bad_val.returncode, 0)
            self.assertEqual(json.loads(bad_val.stdout)["error"], "unsupported_version")

            # 5) preview-import against Song B without mutating Song B
            proj_b_before = proj_b.read_bytes()
            pre_res = subprocess.run(
                [
                    str(py_exe),
                    "-X",
                    "utf8",
                    str(script),
                    "preview-import",
                    str(preset_out),
                    "--current-project",
                    str(proj_b),
                    "--output",
                    str(preview_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(pre_res.returncode, 0, msg=pre_res.stderr)
            pre_json = json.loads(pre_res.stdout)
            self.assertTrue(pre_json["valid"])
            self.assertFalse(pre_json["settings_written"])
            self.assertIn("font", pre_json["changed_fields"])
            self.assertIn("reading", pre_json["changed_fields"])
            self.assertEqual(proj_b.read_bytes(), proj_b_before)
            self.assertTrue(preview_out.is_file())


if __name__ == "__main__":
    unittest.main()
