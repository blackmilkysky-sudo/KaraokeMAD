"""Unit tests for reading_lexicon (Task J · Offline Personal Reading Lexicon & Conflict Checker)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import reading_lexicon as rl


class TestReadingLexicon(unittest.TestCase):
    def test_lexicon_validation_conflicts_duplicates_and_overlaps(self) -> None:
        raw_lex = {
            "version": 1,
            "entries": [
                {"surface": "夢見鳥", "kana": "ユメミドリ", "source": "歌词本", "note": "熟字训"},
                {"surface": "夢見", "kana": "ゆめみ", "source": "通用"},
                {"surface": "風", "kana": "かぜ", "source": "词典A"},
                {"surface": "風", "kana": "ふう", "source": "词典B"},  # same-context conflict!
                {"surface": "風", "kana": "かぜ", "source": "重复"},   # exact duplicate!
                {"surface": "", "kana": "あ"},                         # invalid empty surface
                {"surface": "星", "kana": "hoshi"},                    # invalid romaji in kana field
            ],
        }
        val = rl.validate_lexicon(raw_lex)
        self.assertEqual(val["valid_count"], 4)
        self.assertEqual(len(val["errors"]), 2)
        self.assertEqual(len(val["duplicates"]), 1)
        self.assertEqual(len(val["conflicts"]), 1)
        self.assertEqual(val["conflicts"][0]["surface"], "風")
        self.assertEqual(val["conflicts"][0]["readings"], ["かぜ", "ふう"])
        self.assertTrue(any(o["longer"] == "夢見鳥" and o["shorter"] == "夢見" for o in val["overlaps"]))

    def test_jukujikun_okurigana_halfwidth_space_interleaved_tags_and_repeats(self) -> None:
        entries = [
            {"surface": "夢見鳥", "kana": "ゆめみどり", "source": "官方"},
            {"surface": "夢見", "kana": "ゆめみ", "source": "短词"},
            {"surface": "微睡み", "kana": "まどろみ", "source": "送假名"},
            {"surface": "空門 蒼", "kana": "そらかど あお", "source": "角色名"},
        ]
        lrc = (
            "[ti:Demo]\n"
            "\n"
            "[00:01.00]夢[00:01.30]見[00:01.60]鳥の[00:02.00]微[00:02.40]睡[00:02.80]み[00:03.20]\n"
            "[00:04.00]CV: 空門 蒼[00:06.00]\n"
            "[00:10.00]夢見鳥よ[00:12.00]\n"
        )
        sugs = rl.find_suggestions(lrc, entries)

        # Line 3: 夢見鳥 at offset 0..3 wins over shorter 夢見 (0..2 skipped!), 微睡み at offset 4..7 aligned
        l3 = [s for s in sugs if s["line"] == 3]
        win_bird = next(s for s in l3 if s["surface"] == "夢見鳥")
        self.assertEqual((win_bird["offset"], win_bird["end"], win_bird["status"], win_bird["adopted_kana"]), (0, 3, "suggest", "ゆめみどり"))
        skip_short = next(s for s in l3 if s["surface"] == "夢見")
        self.assertEqual(skip_short["status"], "skipped")
        self.assertIn("夢見鳥", skip_short["reason"])

        oku = next(s for s in l3 if s["surface"] == "微睡み")
        self.assertEqual((oku["offset"], oku["end"], oku["status"], oku["adopted_kana"]), (4, 7, "suggest", "まどろみ"))
        self.assertEqual(oku["alignment"][0]["kanji"], "微睡")
        self.assertEqual(oku["alignment"][0]["kana"], "まどろ")
        self.assertEqual(oku["alignment"][0]["kind"], "okurigana_aligned")

        # Line 4: half-width space inside "空門 蒼" matched at exact visible offset 4..8
        l4 = [s for s in sugs if s["line"] == 4]
        self.assertEqual(len(l4), 1)
        self.assertEqual((l4[0]["offset"], l4[0]["end"], l4[0]["adopted_kana"]), (4, 8, "そらかど あお"))

        # Line 5: repeated chorus occurrence also suggested with original line number 5
        l5 = [s for s in sugs if s["line"] == 5 and s["status"] == "suggest"]
        self.assertEqual(len(l5), 1)
        self.assertEqual((l5[0]["offset"], l5[0]["surface"]), (0, "夢見鳥"))

    def test_existing_ruby_and_kana_header_protection(self) -> None:
        entries = [
            {"surface": "夢見鳥", "kana": "ゆめみどり"},
            {"surface": "恋", "kana": "こい"},
        ]
        # Line 2 has @Ruby protection for 夢見鳥; Line 3 has time-scoped @Ruby for 恋 only at >= 00:05.00
        lrc = (
            "[00:01.00]夢見鳥の恋[00:03.00]\n"
            "[00:06.00]恋の歌[00:08.00]\n"
            "@Ruby1=夢見鳥,ゆめみ\n"
            "@Ruby2=恋,れん,[00:05:00]\n"
        )
        sugs = rl.find_suggestions(lrc, entries)
        by_key = {(s["line"], s["surface"]): s for s in sugs}

        # Line 1 夢見鳥 protected by global @Ruby1
        self.assertEqual(by_key[(1, "夢見鳥")]["status"], "skipped")
        self.assertEqual(by_key[(1, "夢見鳥")]["existing_reading"], "ゆめみ")
        # Line 1 恋 is at 00:01.00 (< 00:05:00) -> NOT protected by @Ruby2 -> suggested!
        self.assertEqual(by_key[(1, "恋")]["status"], "suggest")
        # Line 2 恋 is at 00:06.00 (>= 00:05:00) -> protected by time-scoped @Ruby2!
        self.assertEqual(by_key[(2, "恋")]["status"], "skipped")
        self.assertEqual(by_key[(2, "恋")]["existing_reading"], "れん")

        # Embedded [kana:] header protection
        lrc_kana = "[kana:1こい]\n[00:01.00]恋[00:02.00]\n"
        sugs_k = rl.find_suggestions(lrc_kana, [{"surface": "恋", "kana": "れん"}])
        self.assertEqual(sugs_k[0]["status"], "skipped")
        self.assertEqual(sugs_k[0]["existing_reading"], "こい")

    def test_context_priority_homograph_and_ambiguous_candidates(self) -> None:
        entries = [
            {"surface": "空", "kana": "そら", "left_context": "青い"},
            {"surface": "空", "kana": "から", "right_context": "っぽ"},
            {"surface": "空", "kana": "そら"},
            {"surface": "風", "kana": "かぜ"},
            {"surface": "風", "kana": "ふう"},
        ]
        lrc = (
            "[00:01.00]青い空と空っぽの風[00:05.00]\n"
        )
        sugs = rl.find_suggestions(lrc, entries)
        by_off = {s["offset"]: s for s in sugs}
        # "青い空" -> offset 2, context left="青い" -> そら
        self.assertEqual((by_off[2]["status"], by_off[2]["adopted_kana"]), ("suggest", "そら"))
        # "空っぽ" -> offset 4, context right="っぽ" -> から (context beats context-free "そら"!)
        self.assertEqual((by_off[4]["status"], by_off[4]["adopted_kana"]), ("suggest", "から"))
        # "風" -> offset 8, two equal context-free candidates -> ambiguous, NO auto-adoption!
        self.assertEqual(by_off[8]["status"], "ambiguous")
        self.assertIsNone(by_off[8]["adopted_kana"])
        self.assertEqual({c["kana"] for c in by_off[8]["candidates"]}, {"かぜ", "ふう"})

    def test_cli_check_validate_readonly_lrc_and_overwrite_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "[辞書] 読音 テスト"
            work.mkdir(parents=True, exist_ok=True)
            lex_file = work / "lexicon.json"
            lrc_file = work / "song.lrc"
            out_json = work / "report.json"

            lex_file.write_text(
                json.dumps({"version": 1, "entries": [{"surface": "夢見鳥", "kana": "ゆめみどり"}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            lrc_file.write_text("[00:01.00]夢見鳥[00:03.00]\n", encoding="utf-8")
            lrc_before = lrc_file.read_bytes()

            # --help
            h = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(rl.__file__).resolve()), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(h.returncode, 0)

            # check command
            c = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(rl.__file__).resolve()),
                    "check",
                    str(lex_file),
                    str(lrc_file),
                    "--output",
                    str(out_json),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(c.returncode, 0, c.stderr)
            res = json.loads(c.stdout)
            self.assertEqual(res["summary"]["suggest"], 1)
            self.assertTrue(out_json.is_file())
            # LRC strictly untouched
            self.assertEqual(lrc_file.read_bytes(), lrc_before)

            # Refuses overwriting existing --output
            c2 = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(rl.__file__).resolve()),
                    "validate",
                    str(lex_file),
                    "--output",
                    str(out_json),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertNotEqual(c2.returncode, 0)

    def test_existing_ruby_display_preserves_character_order(self) -> None:
        text = (
            "[00:01.00]日[00:01.30]時[00:01.60]計[00:02.00]\n"
            "@Ruby1=日,ひ\n"
            "@Ruby2=時,と\n"
            "@Ruby3=計,けい\n"
        )
        entries = [{"surface": "日時計", "kana": "ひどけい"}]
        suggs = rl.find_suggestions(text, entries)
        self.assertEqual(len(suggs), 1)
        self.assertEqual(suggs[0]["status"], "skipped")
        self.assertEqual(suggs[0]["existing_reading"], "ひ/と/けい")


if __name__ == "__main__":
    unittest.main()
