import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent / "mad"))
import interchange
import nle_merge
import project_ir as ir


def project():
    p = ir.new_empty_project("Adobe retime test")
    fps = ir.fps_of(p)
    p["media"]["videos"] = [
        {"path":"a.mp4","fps":fps,"duration_frames":168},
        {"path":"b.mp4","fps":fps,"duration_frames":168},
    ]
    clips = [
        {"id":"slow","start":0,"length":96,"frame":9,"source":0,"speed":0.8,"effect":"push"},
        {"id":"fast","start":96,"length":72,"frame":19,"source":1,"speed":1.2,"effect":"dissolve"},
        {"id":"normal","start":168,"length":72,"frame":40,"source":0},
    ]
    p["tracks"]["video"] = [{"clips": clips}]
    p["tracks"]["audio"] = [{"id":"A2","path":"trim.wav","offset_sec":.3,"source_in_sec":.1,"duration_sec":3.0}]
    return ir.normalize_project(p)


class AdobeRetimeTest(unittest.TestCase):
    def test_pr_warped_and_true_source_coordinates_are_independent(self):
        with TemporaryDirectory() as tmp:
            p = project()
            out = interchange.export_fcp7_xml(p, Path(tmp) / "retime.xml")
            clips = ET.parse(out).findall("./sequence/media/video/track/clipitem")
            self.assertEqual(len(clips), 3)
            for tag, ci, original, expected_in in zip(
                ("slow","fast"), clips, p["tracks"]["video"][0]["clips"], (11, 16)
            ):
                start, length, src_in, speed = (original[k] for k in ("start","length","frame","speed"))
                with self.subTest(tag=tag):
                    self.assertEqual(int(ci.findtext("start")), start)
                    self.assertEqual(int(ci.findtext("end")), start + length)
                    self.assertEqual(int(ci.findtext("in")), expected_in)
                    self.assertEqual(int(ci.findtext("out")), expected_in + length)
                    self.assertEqual(int(ci.findtext("pproTicksIn")), round(expected_in * speed * 10594584000))
                    e = ci.find("./filter/effect[effectid='timeremap']")
                    self.assertAlmostEqual(float(e.findtext("./parameter[parameterid='speed']/value")), speed * 100)
                    g = e.find("./parameter[parameterid='graphdict']")
                    self.assertIn(f"KM_SOURCE_FRAME={src_in}", ci.findtext("./comments/mastercomment1"))
                    self.assertAlmostEqual(float(g.findtext("./keyframe[speedkfin='TRUE']/value")), expected_in * speed)
                    self.assertAlmostEqual(float(g.findtext("./keyframe[speedkfout='TRUE']/value")),
                                           (expected_in + length) * speed)
            self.assertIsNone(clips[2].find("./filter/effect[effectid='timeremap']"))
            r = interchange.import_fcp7_xml(out)["tracks"]["video"][0]["clips"]
            self.assertEqual([(c["start"],c["length"],c["frame"],c["speed"]) for c in r],
                             [(0,96,9,.8),(96,72,19,1.2),(168,72,40,1.)])

    def test_retime_overlay_xml_path_and_unverified_mixed_fps_guard(self):
        with TemporaryDirectory() as tmp:
            p = project()
            p["media"]["videos"][1]["fps"] = 30
            out = interchange.export_fcp7_xml(p, Path(tmp) / "mixed.xml")
            cs = ET.parse(out).findall("./sequence/media/video/track/clipitem")
            self.assertIsNotNone(cs[0].find("./filter/effect[effectid='timeremap']"))
            self.assertIsNone(cs[1].find("./filter/effect[effectid='timeremap']"))
            self.assertEqual(cs[1].findtext("in"), "19")
            warnings = interchange.export_warnings(p, ("pr_xml", "pr_jsx"))
            self.assertTrue(any("跨帧率" in w for w in warnings))
            self.assertTrue(any("旧 PR JSX" in w for w in warnings))
            pr, _ = interchange.export_pr_jsx(p, Path(tmp) / "PR.jsx")
            script = pr.read_text(encoding="utf-8-sig")
            self.assertIn('"requires_retime_xml": true', script)
            self.assertLess(script.index("if (plan.requires_retime_xml)"), script.index("app.newProject("))

    def test_ae_routes_share_retime_audio_placement_and_trim(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "test.lrc"
            path.write_text("[00:01.04]原[00:01.50]声[00:02.00]\n[00:04.10]月[00:04.60]光[00:05.00]\n",
                            encoding="utf8")
            p = project()
            plain = interchange.export_ae_jsx(p, root / "AE.jsx")
            combo = root / "merged.jsx"
            nle_merge.export_merged_ae_jsx(path, combo, mad_project=p)
            for dest in (plain, combo):
                txt = dest.read_text(encoding="utf-8-sig")
                self.assertIn(interchange.AE_LAYER_TIMING_JS.strip(), txt)
                self.assertIn("layer.stretch = 100 / speed", txt)
                self.assertIn("clip.frame / sourceRate", txt)
                self.assertIn("layer.inPoint = first", txt)
                self.assertIn("layer.outPoint = last", txt)
                self.assertIn("kmAddAudioLayer(master,", txt)
                self.assertNotIn("layer.startTime = (c.start - c.frame) / rate", txt)


if __name__ == "__main__":
    unittest.main()
