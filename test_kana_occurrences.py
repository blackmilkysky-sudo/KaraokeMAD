import unittest
import main_kana as k
import karaoke, dual_ruby

class Choices(unittest.TestCase):
    def test_roundtrip_and_render(self):
        raw = "[00:01.00]あ[00:01.50]あ[00:02.00]\n[00:03.00]ああ[00:04.00]\n"
        mode = k.set_mode(raw, k.HENTAI)
        chosen = k.choose_variant(mode, 0, 1, "𛀃")
        self.assertIn("[00:01.00]𛀂[00:01.50]𛀃[00:02.00]", k.export_main(chosen))
        self.assertNotIn(k.VARIANT_PREFIX, k.export_main(chosen))
        self.assertIn("𛀂𛀃", [l.text for l in karaoke.parse_lrc(chosen)[0]])
        self.assertEqual(dual_ruby.build_dual_ruby(chosen)[0].projection.main, "𛀂𛀃")
        moved = chosen.replace("00:01.50", "00:01.60")
        self.assertIn("00:01.60]𛀃", k.export_main(moved))
        self.assertFalse(k.document_choices(chosen.replace("ああ", "あい")))
        self.assertFalse(k.document_choices(k.choose_variant(chosen, 0, 1, "")))

if __name__ == "__main__":
    unittest.main()
