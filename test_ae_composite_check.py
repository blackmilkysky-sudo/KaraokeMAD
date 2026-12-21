import unittest
from pathlib import Path
import tempfile
import numpy as np
from unittest.mock import patch

from tools import verify_ae_composite as qc


class TestAeCompositeCheck(unittest.TestCase):
    def setUp(self):
        self.bg = np.zeros((108, 192, 3), dtype=np.uint8)
        self.bg[:, :, 0] = 220

    def test_subtitle_only_changes_bottom_region(self):
        video = self.bg.copy()
        video[75:95,70:122] = (20, 200, 250)
        result = qc.compare_frames(self.bg, video)
        self.assertEqual(result["state"], "background_preserved")
        self.assertEqual(result["background_mean_rgb_error"], 0)
        self.assertGreater(result["subtitle_zone_changed_fraction"], 0.1)

    def test_black_layer_not_passed_just_because_subtitles_survive(self):
        video = np.zeros_like(self.bg)
        video[75:95,70:122] = (20, 200, 250)
        self.assertEqual(qc.compare_frames(self.bg, video)["state"], "background_blackout")
        video = np.full_like(self.bg, 140)
        self.assertEqual(qc.compare_frames(self.bg, video)["state"], "background_mismatch")

    def test_dark_reference_cannot_pass_and_missing_sample_stays_visible(self):
        dark = np.zeros_like(self.bg)
        self.assertEqual(qc.compare_frames(dark, dark)["state"], "inconclusive_dark_reference")
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "background.mp4", Path(d) / "merged.mp4"
            a.touch()
            b.touch()
            with patch.object(qc, "_sample_frame", side_effect=[dark, dark, ValueError("missing")]):
                result = qc.inspect_render(a, b, [.3, .1, .1])
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual([r["state"] for r in result["samples"]],
                         ["inconclusive_dark_reference", "sample_unavailable"])

    def test_visible_matched_background_alone_does_not_prove_subtitle(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "background.mp4", Path(d) / "merged.mp4"
            a.touch()
            b.touch()
            with patch.object(qc, "_sample_frame", return_value=self.bg):
                self.assertEqual(qc.inspect_render(a,b,[.1])["status"], "needs_review")
        with self.assertRaises(ValueError):
            qc.compare_frames(self.bg, self.bg, zone=(0, 0, 1, 1))


if __name__ == "__main__":
    unittest.main()
