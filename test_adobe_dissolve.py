"""Cross-check the Premiere and After Effects exports against the MAD monitor."""
from pathlib import Path
import json
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent / "mad"))
import interchange
import nle_merge
import project_ir as ir
import render
from test_adobe_retime import project


class AdobeDissolveTest(unittest.TestCase):
    def test_pr_solo_preserves_audible_mix_on_both_stereo_ports(self):
        p = project()
        tracks = p["tracks"]["audio"]
        tracks.insert(0, dict(tracks[0], id="A1", path="main.wav"))
        for solo, mute, expected in (
            ((), (), (True, True)),
            ((1,), (), (False, True)),
            ((0,), (0,), (False, False)),
            ((0, 1), (1,), (True, False)),
            ((0, 1), (), (True, True)),
        ):
            for i, track in enumerate(tracks):
                track.update(solo=i in solo, mute=i in mute)
            with self.subTest(solo=solo, mute=mute), TemporaryDirectory() as tmp:
                path = interchange.export_fcp7_xml(p, Path(tmp) / "solo.xml")
                rows = ET.parse(path).findall("./sequence/media/audio/track")
                self.assertEqual(len(rows), 4)
                for row, audible in zip(rows, (expected[0],) * 2 + (expected[1],) * 2):
                    value = "TRUE" if audible else "FALSE"
                    self.assertEqual(row.findtext("enabled"), value)
                    self.assertEqual(row.findtext("clipitem/enabled"), value)
                back = interchange.import_fcp7_xml(path)["tracks"]["audio"]
                self.assertEqual(tuple(not t["mute"] for t in back), expected)
                self.assertEqual(any("Solo" in w for w in interchange.export_warnings(p, ("pr_xml",))),
                                 bool(solo))
                self.assertEqual([t["solo"] for t in tracks], [i in solo for i in range(2)])

    def test_pr_trimmed_solo_keeps_other_tracks_silent(self):
        p = project()
        p["tracks"]["audio"].append(dict(id="A3", path="empty.wav", solo=True,
                                        duration_sec=.5, offset_sec=-1))
        with TemporaryDirectory() as tmp:
            path = interchange.export_fcp7_xml(p, Path(tmp) / "solo.xml")
            xml = ET.parse(path)
            rows = xml.findall("./sequence/media/audio/track")
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row.findtext("clipitem/enabled"), "FALSE")
                # PR may leave only the clip disabled after a track edit.
                row.find("enabled").text = "TRUE"
            xml.write(path, encoding="utf-8")
            back = interchange.import_fcp7_xml(path)["tracks"]["audio"]
            self.assertEqual([t["mute"] for t in back], [True])

    def test_pr_handle_warning_respects_shot_boundary_without_file_duration(self):
        p = project()
        a, b, _ = p["tracks"]["video"][0]["clips"]
        a.update(frame=1533, shot="1-15", speed=1., length=32, start=64)
        b.update(transition_in=8)
        p["media"]["videos"][0]["duration_frames"] = 0
        for source, start, end, warn in ((0, 1532, 1566, True), (1, 1532, 1566, False),
                                         (0, 1534, 1566, False), (0, 1532, 1573, False)):
            library = {"1-15": dict(source=source, start=start, end=end)}
            with patch.object(ir, "load_shot_library", return_value=library):
                warnings = interchange.export_warnings(p, ("pr_xml",))
            self.assertEqual(any("切点 F96，需 8 帧，余 1 帧" in w for w in warnings), warn)

    def test_pr_limits_native_overlap_without_rewriting_the_edit(self):
        p = project()
        a, b, _ = p["tracks"]["video"][0]["clips"]
        a.update(frame=10, shot="shot", speed=1.)
        b.update(transition_in=8)
        for end, expected in ((106, 0), (107, 0), (108, 2), (111, 5), (114, 8)):
            library = {"shot": dict(source=0, start=8, end=end)}
            with self.subTest(end=end), TemporaryDirectory() as tmp, \
                    patch.object(ir, "load_shot_library", return_value=library):
                path = interchange.export_fcp7_xml(p, Path(tmp) / "cut.xml")
                track = ET.parse(path).find("./sequence/media/video/track")
                transitions = [(int(t.findtext("start")), int(t.findtext("end")))
                               for t in track.findall("transitionitem")]
                self.assertEqual(transitions, [(96, 96 + expected)] if expected else [])
                self.assertEqual(track.findall("clipitem")[1].findtext("start"), "96")
                self.assertEqual(interchange.import_fcp7_xml(path)["tracks"]["video"][0]
                                 ["clips"][1]["transition_in"], 8)
                messages = interchange.export_warnings(p, ("pr_xml",))
                self.assertEqual(any("改为硬切" in w for w in messages), expected == 0)
                self.assertEqual(any("缩短至" in w for w in messages), 0 < expected < 8)
                self.assertEqual(interchange.ae_video_plan(p)[1]["blend"], 8)

    def test_pr_handles_use_snapped_retimed_source(self):
        p = project()
        a, b, _ = p["tracks"]["video"][0]["clips"]
        a.update(frame=19, speed=1.2, shot="shot")
        b.update(transition_in=8)
        # PR in = round(19/1.2) = 16, out = 112. The shot ends at source
        # frame 139, allowing floor(139/1.2) - 112 = 3 full overlap frames.
        library = {"shot": dict(source=0, start=0, end=139)}
        with TemporaryDirectory() as tmp, patch.object(ir, "load_shot_library", return_value=library):
            xml = interchange.export_fcp7_xml(p, Path(tmp) / "retime.xml")
            self.assertEqual(ET.parse(xml).findtext(".//transitionitem/end"), "99")

    def test_pr_audio_delay_stays_within_half_frame(self):
        for fps in (24000 / 1001, 25, 60):
            for start in (0., .01, .49, .51, 1.49, 2.51, 8.49):
                for trim in (0., .49, .51, 3.51, 9.49):
                    track = dict(offset_sec=start / fps, source_in_sec=trim / fps)
                    at, first, last = interchange._pr_audio_bounds(track, fps, 3.)
                    self.assertGreaterEqual(at, 0)
                    self.assertLess(first, last)
                    self.assertLessEqual(abs((at - first) - (start - trim)), .500001)
                    self.assertLessEqual(abs(at - start), 1.)

    def test_pr_fully_trimmed_track_does_not_consume_stereo_ports(self):
        p = project()
        p["tracks"]["audio"].insert(0, dict(id="A1", path="gone.wav", offset_sec=-.4,
                                           source_in_sec=.2, duration_sec=.5))
        warnings = interchange.export_warnings(p, ("pr_xml",))
        self.assertTrue(any("跳过音轨 A1" in w for w in warnings), warnings)
        self.assertFalse(any("跳过音轨 A2" in w for w in warnings), warnings)
        with TemporaryDirectory() as tmp:
            path = interchange.export_fcp7_xml(p, Path(tmp) / "skip.xml")
            rows = ET.parse(path).findall("./sequence/media/audio/track/clipitem")
            self.assertEqual([row.get("id") for row in rows], ["audioitem-A2", "audioitem-A2-right"])
            for row in rows:
                self.assertEqual([x.text for x in row.findall("link/trackindex")], ["1", "2"])
                self.assertLessEqual(int(row.findtext("out")), int(row.findtext("duration")))

    @unittest.skipUnless(shutil.which("node"), "Optional Node.js JSX simulation")
    def test_ae_master_holds_only_rounded_tail(self):
        p = project()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lrc = root / "lyrics.lrc"
            lrc.write_text("[00:01.00]原[00:02.00]\n", encoding="utf8")
            # 240 frames end at 10.010s. The last master sample at 10.0167s
            # falls outside CUT only when audio rounds the duration up.
            for duration, hold in ((10.01, False), (10.029, True), (10.50, False)):
                p["duration_sec"] = duration
                plain = interchange.export_ae_jsx(p, root / "plain.jsx")
                merged = root / "merged.jsx"
                nle_merge.export_merged_ae_jsx(lrc, merged, mad_project=p, overwrite=True)
                for path in (plain, merged):
                    with self.subTest(duration=duration, path=path.name):
                        output = subprocess.check_output(["node", "tools/check_ae_layers.js", str(path)],
                                                         encoding="utf8", timeout=20)
                        before, prev, last = json.loads(output)["tail"]
                        self.assertAlmostEqual(prev - before, 1 / 60)
                        self.assertAlmostEqual(last - prev, 0 if hold else 1 / 60)
                        if hold:
                            self.assertAlmostEqual(last, 10.)

    def test_pr_stereo_source_ports_are_native_linked_and_read_back_once(self):
        p = project()
        p["tracks"]["audio"][0].update(gain_db=-3.0, mute=True)
        with TemporaryDirectory() as tmp:
            out = interchange.export_fcp7_xml(p, Path(tmp) / "edit.xml")
            doc = ET.parse(out)
            left, right = doc.findall("./sequence/media/audio/track")
            a, b = left.find("clipitem"), right.find("clipitem")
            self.assertEqual([a.findtext("sourcetrack/trackindex"), b.findtext("sourcetrack/trackindex")],
                             ["1", "2"])
            self.assertEqual([left.get("currentExplodedTrackIndex"), right.get("currentExplodedTrackIndex")],
                             ["0", "1"])
            self.assertEqual(a.find("file").get("id"), b.find("file").get("id"))
            self.assertEqual([x.text for x in a.findall("file/media/audio/audiochannel/sourcechannel")],
                             ["1", "2"])
            self.assertEqual({x.text for x in b.findall("link/linkclipref")}, {a.get("id"), b.get("id")})
            tracks = interchange.import_fcp7_xml(out)["tracks"]["audio"]
            self.assertEqual(len(tracks), 1)
            self.assertAlmostEqual(tracks[0]["gain_db"], -3, places=4)
            self.assertTrue(tracks[0]["mute"])
            # Native editors can unlink a pair; do not accidentally discard a
            # distinct source channel if its new timing differs.
            b.find("start").text = str(int(b.findtext("start")) + 1)
            doc.write(out, encoding="utf-8")
            self.assertEqual(len(interchange.import_fcp7_xml(out)["tracks"]["audio"]), 2)

    def test_pr_mono_metadata_does_not_create_a_nonexistent_right_channel(self):
        p = project()
        p["media"]["audios"] = [{"path": p["tracks"]["audio"][0]["path"], "channels": 1, "sample_rate": 44100}]
        with TemporaryDirectory() as tmp:
            out = interchange.export_fcp7_xml(p, Path(tmp) / "edit.xml")
            rows = ET.parse(out).findall("./sequence/media/audio/track")
            self.assertEqual(len(rows), 1)
            a = rows[0].find("clipitem")
            self.assertEqual(a.findtext("file/media/audio/channelcount"), "1")
            self.assertEqual(a.findtext("file/media/audio/samplecharacteristics/samplerate"), "44100")
    def test_pr_starts_at_cut_and_uses_monitor_duration(self):
        p = project()
        a, b, _ = p["tracks"]["video"][0]["clips"]
        with TemporaryDirectory() as tmp:
            for outgoing, incoming, effect, gap, expected in (
                (0, 0, "dissolve", 0, 7), (5, 0, "cut", 0, 5),
                (5, 8, "push", 0, 8), (0, 100, "cut", 0, 36),
                (8, 8, "dissolve", 1, 0), (0, 0, "cut", 0, 0),
            ):
                with self.subTest(outgoing=outgoing, incoming=incoming, gap=gap):
                    a.update(transition_out=outgoing, length=96 - gap)
                    b.update(transition_in=incoming, effect=effect)
                    out = interchange.export_fcp7_xml(p, Path(tmp) / "edit.xml")
                    items = ET.parse(out).findall(".//video/track/transitionitem")
                    self.assertEqual(len(items), int(bool(expected)))
                    self.assertEqual(interchange.ae_video_plan(p)[1].get("blend", 0), expected)
                    if expected:
                        self.assertEqual([items[0].findtext(k) for k in
                                          ("start", "end", "alignment", "cutPointTicks")],
                                         ["96", str(96 + expected), "start", "0"])
                    left, right, _ = interchange.import_fcp7_xml(out)["tracks"]["video"][0]["clips"]
                    self.assertEqual((left["transition_out"], right["transition_in"]), (outgoing, incoming))

    def test_native_pr_transition_bounds_retime_and_reused_master_comment(self):
        p = project()
        with TemporaryDirectory() as tmp:
            path = interchange.export_fcp7_xml(p, Path(tmp) / "native.xml")
            xml = ET.parse(path)
            a, b, c = xml.findall(".//video/track/clipitem")
            a.find("end").text = b.find("start").text = "-1"
            for clip in (a, c):
                ET.SubElement(clip, "masterclipid").text = "master-29"
            c.find("comments/mastercomment1").text = a.findtext("comments/mastercomment1")
            trans = xml.find(".//transitionitem")
            trans.find("start").text, trans.find("end").text = "92", "100"
            trans.find("alignment").text = "center"
            trans.find("cutPointTicks").text = "42378336000"
            b.find("comments/mastercomment1").text = ""
            b.find(".//keyframe[speedkfin='TRUE']/value").text = "14"
            b.find(".//keyframe[speedkfout='TRUE']/value").text = "104"
            xml.write(path, encoding="utf-8")
            result = interchange.import_fcp7_xml(path)["tracks"]["video"][0]["clips"]
            self.assertEqual([(v["start"], v["length"], v["speed"]) for v in result],
                             [(0, 96, .8), (96, 72, 1.2), (168, 72, 1)])
            self.assertEqual(result[1]["transition_in"], 8)
            self.assertEqual(result[1]["frame"], 18)
            self.assertEqual(result[2]["effect"], "cut")
            b.find(".//keyframe[speedkfin='TRUE']/value").text = "16"
            b.find(".//keyframe[speedkfout='TRUE']/value").text = "105"
            xml.write(path, encoding="utf-8")
            result = interchange.import_fcp7_xml(path)["tracks"]["video"][0]["clips"]
            self.assertEqual(result[1]["frame"], 19)
            trans.find("start").text, trans.find("end").text = "96", "104"
            trans.find("alignment").text = "start"
            trans.remove(trans.find("cutPointTicks"))
            xml.write(path, encoding="utf-8")
            result = interchange.import_fcp7_xml(path)["tracks"]["video"][0]["clips"]
            self.assertEqual((result[1]["start"], result[1]["frame"]), (96, 16))

    def test_audio_source_trim_not_applied_twice(self):
        p = project()
        fps = ir.fps_of(p)
        with TemporaryDirectory() as tmp:
            for offset, start, trim in [(.3, 7, 2), (-.3, 0, 10), (0, 0, 2)]:
                p["tracks"]["audio"][0]["offset_sec"] = offset
                path = interchange.export_fcp7_xml(p, Path(tmp) / "audio.xml")
                for _ in range(2):
                    result = interchange.import_fcp7_xml(path)
                    track = result["tracks"]["audio"][0]
                    self.assertAlmostEqual(track["offset_sec"], start / fps, places=4)
                    self.assertAlmostEqual(track["source_in_sec"], trim / fps, places=4)
                    interchange.export_fcp7_xml(result, path)

    def test_ae_handle_respects_shot_boundary_and_source_rate(self):
        p = project()
        a, b, _ = p["tracks"]["video"][0]["clips"]
        a.update(shot="left", speed=1., frame=0)
        b.update(transition_in=8, transition_out=4)
        p["media"]["videos"][0]["fps"] = ir.fps_of(p) * 2
        for end, expected in [(208, 8), (198, 3), (192, 0)]:
            with patch.object(ir, "load_shot_library", return_value={"left": dict(source=0, start=0, end=end)}):
                left, middle, right = interchange.ae_video_plan(p)
            self.assertEqual((left["tail"], middle["blend"], middle["tail"], right["blend"]), (8, 8, 4, 4))
            self.assertEqual(left.get("handle", 8), expected)
            self.assertEqual("ramp" in left, expected < 8)

    @unittest.skipUnless(shutil.which("node"), "Optional Node.js JSX simulation")
    def test_ae_generated_layers_and_reverse_script(self):
        p = project()
        fps = ir.fps_of(p)
        clips = p["tracks"]["video"][0]["clips"]
        clips[0].update(shot="first", transition_out=8)
        clips[1].update(transition_in=8, transition_out=4)
        clips[2].update(opacity=0, scale=80)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lrc = root / "lyrics.lrc"
            lrc.write_text("[00:01.00]原[00:01.50]声[00:02.00]\n", encoding="utf8")
            for end in (86, 89, 110):
                library = {"first": dict(source=0, start=0, end=end)}
                with patch.object(ir, "load_shot_library", return_value=library):
                    plain = interchange.export_ae_jsx(p, root / "plain.jsx")
                    merged = root / "merged.jsx"
                    nle_merge.export_merged_ae_jsx(lrc, merged, mad_project=p, overwrite=True)
                for path in (plain, merged):
                    proc = subprocess.run(["node", "tools/check_ae_layers.js", str(path)],
                                          capture_output=True, encoding="utf8", timeout=20)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    data = json.loads(proc.stdout)
                    for original, back in zip(clips, data["ir"]["tracks"]["video"][0]["clips"], strict=True):
                        for key in ("start", "length", "frame", "effect", "transition_in",
                                    "transition_out", "speed", "scale", "opacity"):
                            self.assertEqual(original[key], back[key], key)
                    audio = data["ir"]["tracks"]["audio"][0]
                    self.assertEqual([audio[k] for k in ("offset_sec", "source_in_sec", "duration_sec")],
                                     [.3, .1, 3.])
                    self.assertEqual(len(data["samples"]), 240)
                    for frame, layers in enumerate(data["samples"]):
                        idx = int(frame >= 96) + int(frame >= 168)
                        expected = list(render.preview_layers(clips, idx, frame, fps, p["media"]["videos"], library))
                        for actual, ref in zip(layers, expected, strict=True):
                            self.assertEqual(actual["frame"], ref[1], (path, frame))
                            self.assertAlmostEqual(actual["alpha"], ref[-1])

    def test_pr_non_integer_cuts_retime_short_cap_and_insufficient_tail_nodes(self):
        # Hand-computed 24000/1001 PR XML nodes (1 frame = 1001/24000 s, 10_594_584_000 PPro ticks):
        # - c1 [0, 37)   (cut 37 = 1.5432s): frame=13, speed=0.8, push, v0 dur=100
        #   tin=round(13/0.8)=16, tout=53, tend=ceil(100/0.8)=125
        #   source span [12.8, 42.4] (in-point snap -0.2 <= 0.4), ticksIn=135610675200, ticksOut=449210361600
        #   push scale keyframes in warped clock: 16 + round(36*j/4) -> [16, 25, 34, 43, 52]
        # - c1->c2 dissolve (req 8, short odd c2 len=11 -> cap int(11/2)=5): [37, 42), alignment=start
        # - c2 [37, 48)  (cut 48 = 2.0020s): frame=19, speed=1.2, v1 dur=35 (short tail!)
        #   tin=round(19/1.2)=16, tout=27, tend=ceil(35/1.2)=30 -> only 3 warped frames (2.6 src frames) left
        #   source span [19.2, 32.4] (in-point snap +0.2 <= 0.6), ticksIn=203416012800, ticksOut=343264521600
        #   note: speedkfend = 30*1.2 = 36 > v1 file duration 35
        # - c2->c3 dissolve (req 8, outgoing short c2 len=11 -> cap 5): [48, 53), exceeds c2's 3-frame handle
        # - c3 [48, 73)  (cut 73 = 3.0447s): frame=75, len=25, speed=1.0, v0 dur=100 -> in=75, out=100 (0 handle!)
        # - c3->c4 default dissolve (0.28s -> round(0.28*24000/1001)=7): [73, 80), c3 has 0 handle frames
        # - c4 [73, 103): frame=0, len=30, speed=1.0, v1 dur=35 -> in=0, out=30
        p = ir.new_empty_project("PR whole-song edge check")
        p["fps"] = {"num": 24000, "den": 1001}
        fps = 24000 / 1001
        p["media"]["videos"] = [
            {"path": "v0.mp4", "fps": fps, "duration_frames": 100},
            {"path": "v1.mp4", "fps": fps, "duration_frames": 35},
        ]
        p["tracks"]["video"] = [{
            "clips": [
                {"id": "c1", "start": 0, "length": 37, "frame": 13, "source": 0, "speed": 0.8, "effect": "push"},
                {"id": "c2", "start": 37, "length": 11, "frame": 19, "source": 1, "speed": 1.2,
                 "effect": "dissolve", "transition_in": 8},
                {"id": "c3", "start": 48, "length": 25, "frame": 75, "source": 0, "speed": 1.0,
                 "effect": "dissolve", "transition_in": 8},
                {"id": "c4", "start": 73, "length": 30, "frame": 0, "source": 1, "speed": 1.0,
                 "effect": "dissolve"},
            ]
        }]
        p["tracks"]["audio"] = []
        p = ir.normalize_project(p)

        with TemporaryDirectory() as tmp:
            out = interchange.export_fcp7_xml(p, Path(tmp) / "edges.xml")
            seq = ET.parse(out).find("./sequence")
            self.assertEqual(seq.findtext("duration"), "103")
            self.assertEqual(seq.findtext("./rate/timebase"), "24")
            self.assertEqual(seq.findtext("./rate/ntsc"), "TRUE")

            track = seq.find("./media/video/track")
            order = [e.tag for e in track if e.tag in ("clipitem", "transitionitem")]
            self.assertEqual(
                order,
                ["clipitem", "transitionitem", "clipitem", "transitionitem", "clipitem", "transitionitem", "clipitem"],
            )
            c1, c2, c3, c4 = track.findall("clipitem")
            t1, t2, t3 = track.findall("transitionitem")

            # Verify real transitionitem host nodes (never reading KM_* comments).
            for ti, exp_start, exp_end in ((t1, "37", "42"), (t2, "48", "53"), (t3, "73", "80")):
                self.assertEqual(
                    [ti.findtext(k) for k in ("start", "end", "alignment", "cutPointTicks",
                                              "rate/timebase", "rate/ntsc", "effect/effectid")],
                    [exp_start, exp_end, "start", "0", "24", "TRUE", "Cross Dissolve"],
                )

            # Verify retimed c1 (0.8x + push) warped in/out, PPro ticks, timeremap graph, and push keyframes.
            self.assertEqual(
                [int(c1.findtext(k)) for k in ("start", "end", "in", "out", "duration",
                                               "pproTicksIn", "pproTicksOut")],
                [0, 37, 16, 53, 125, 135_610_675_200, 449_210_361_600],
            )
            c1_tr = c1.find("./filter/effect[effectid='timeremap']")
            self.assertAlmostEqual(float(c1_tr.findtext("./parameter[parameterid='speed']/value")), 80.0)
            self.assertAlmostEqual(float(c1_tr.findtext(".//keyframe[speedkfin='TRUE']/value")), 12.8)
            self.assertAlmostEqual(float(c1_tr.findtext(".//keyframe[speedkfout='TRUE']/value")), 42.4)
            self.assertEqual(
                [int(kf.findtext("when")) for kf in c1.findall("./filter/effect[effectid='basic']//keyframe")],
                [16, 25, 34, 43, 52],
            )

            # Verify short retimed c2 (1.2x, 11 frames) and record its insufficient handle relative to t2 (3 < 5).
            self.assertEqual(
                [int(c2.findtext(k)) for k in ("start", "end", "in", "out", "duration",
                                               "pproTicksIn", "pproTicksOut")],
                [37, 48, 16, 27, 30, 203_416_012_800, 343_264_521_600],
            )
            c2_tr = c2.find("./filter/effect[effectid='timeremap']")
            self.assertAlmostEqual(float(c2_tr.findtext("./parameter[parameterid='speed']/value")), 120.0)
            self.assertAlmostEqual(float(c2_tr.findtext(".//keyframe[speedkfin='TRUE']/value")), 19.2)
            self.assertAlmostEqual(float(c2_tr.findtext(".//keyframe[speedkfout='TRUE']/value")), 32.4)
            self.assertEqual(int(c2.findtext("./file/duration")), 35)
            self.assertEqual(int(c2.findtext("duration")) - int(c2.findtext("out")), 3)

            # Verify c3 reaches exact v0 source end (0 handle frames before 7-frame dissolve t3) and c4 bounds.
            self.assertEqual([int(c3.findtext(k)) for k in ("start", "end", "in", "out", "duration")],
                             [48, 73, 75, 100, 100])
            self.assertIsNone(c3.find("./filter/effect[effectid='timeremap']"))
            self.assertEqual(int(c1.findtext("./file/duration")), 100)
            self.assertEqual(int(c1.findtext("./file/duration")) - int(c3.findtext("out")), 0)
            self.assertEqual([int(c4.findtext(k)) for k in ("start", "end", "in", "out", "duration")],
                             [73, 103, 0, 30, 35])
            self.assertIsNone(c4.find("./filter/effect[effectid='timeremap']"))

            # Known limitation: PR XML does not auto-slow insufficient handles, so warning must be emitted.
            warnings = interchange.export_warnings(p, ("pr_xml",))
            self.assertTrue(any("前镜尾部余量" in w for w in warnings), warnings)
            self.assertTrue(any("c2 → c3（切点 F48，需 5 帧，余 2 帧）" in w for w in warnings), warnings)
            self.assertTrue(any("c3 → c4（切点 F73，需 7 帧，余 0 帧）" in w for w in warnings), warnings)
            self.assertFalse(any("c1 → c2" in w for w in warnings), warnings)

    def test_pr_dual_audio_tracks_offsets_links_and_frame_quantization(self):
        # Hand-computed 24000/1001 dual-audio PR XML nodes (1 frame = 1001/24000 s ~= 41.708 ms):
        # - A1 stereo: offset=0.0, source_in=0.0, dur=5.005s -> 5.005*24000/1001 = 120 frames [0, 120)
        #   exploded onto XML audio tracks 1 & 2 (file-a-1).
        # - A2 stereo (positive offset + source_in rounding in opposite directions):
        #   source_in=0.146s -> 4; delay=0.354-0.146=0.208s -> 5; start=4+5=9;
        #   dur=3.0s -> round(71.9281) = 72; out=72; end = 9 + (72 - 4) = 77;
        #   exploded onto XML audio tracks 3 & 4 (file-a-2), no pproTicksIn/Out (known frame-level quantization).
        # - A2 mono (negative offset=-0.25s + source_in=0.10s -> combined trim 0.35s):
        #   in=round(0.35*24000/1001)=round(8.3916)=8, start=0, out=72, end=64 on lone XML audio track 3.
        p = ir.new_empty_project("PR dual audio check")
        p["fps"] = {"num": 24000, "den": 1001}
        fps = 24000 / 1001
        p["media"]["videos"] = [{"path": "v0.mp4", "fps": fps, "duration_frames": 144}]
        p["tracks"]["video"] = [{"clips": [{"id": "c1", "start": 0, "length": 120, "frame": 0, "source": 0}]}]
        p["media"]["audios"] = [
            {"path": "main.wav", "channels": 2, "sample_rate": 48000, "duration_sec": 5.005},
            {"path": "aux.wav", "channels": 2, "sample_rate": 48000, "duration_sec": 3.0},
        ]
        p["tracks"]["audio"] = [
            {"id": "A1", "name": "Main", "role": "main", "path": "main.wav",
             "offset_sec": 0.0, "source_in_sec": 0.0, "duration_sec": 5.005, "gain_db": 0.0},
            {"id": "A2", "name": "Aux", "role": "aux", "path": "aux.wav",
             "offset_sec": 0.354, "source_in_sec": 0.146, "duration_sec": 3.0, "gain_db": -6.0},
        ]
        p = ir.normalize_project(p)

        with TemporaryDirectory() as tmp:
            out_pos = interchange.export_fcp7_xml(p, Path(tmp) / "dual_pos.xml")
            tracks = ET.parse(out_pos).findall("./sequence/media/audio/track")
            self.assertEqual(len(tracks), 4)
            a1_l, a1_r, a2_l, a2_r = (tr.find("clipitem") for tr in tracks)

            for ci in (a1_l, a1_r):
                self.assertEqual([int(ci.findtext(k)) for k in ("start", "end", "in", "out", "duration")],
                                 [0, 120, 0, 120, 120])
                self.assertEqual(ci.find("file").get("id"), "file-a-1")
                self.assertEqual(
                    [(ln.findtext("linkclipref"), ln.findtext("trackindex")) for ln in ci.findall("link")],
                    [("audioitem-A1", "1"), ("audioitem-A1-right", "2")],
                )

            for idx_ch, (tr, ci) in enumerate(((tracks[2], a2_l), (tracks[3], a2_r)), 1):
                self.assertEqual(tr.get("totalExplodedTrackCount"), "2")
                self.assertEqual(tr.get("currentExplodedTrackIndex"), str(idx_ch - 1))
                self.assertEqual(tr.findtext("outputchannelindex"), str(idx_ch))
                self.assertEqual(ci.findtext("sourcetrack/trackindex"), str(idx_ch))
                self.assertEqual(ci.find("file").get("id"), "file-a-2")
                self.assertEqual([int(ci.findtext(k)) for k in ("start", "end", "in", "out", "duration")],
                                 [9, 77, 4, 72, 72])
                self.assertEqual(ci.findtext("rate/timebase"), "24")
                self.assertEqual(ci.findtext("rate/ntsc"), "TRUE")
                self.assertIsNone(ci.find("pproTicksIn"))
                self.assertIsNone(ci.find("pproTicksOut"))
                self.assertEqual(
                    [(ln.findtext("linkclipref"), ln.findtext("trackindex")) for ln in ci.findall("link")],
                    [("audioitem-A2", "3"), ("audioitem-A2-right", "4")],
                )
                self.assertAlmostEqual(
                    float(ci.findtext(".//parameter[parameterid='level']/value")),
                    10.0 ** (-6.0 / 20.0),
                    places=5,
                )

            start, trim = (int(a2_l.findtext(k)) for k in ("start", "in"))
            self.assertLessEqual(abs(trim / fps - 0.146), .5 / fps)
            self.assertLessEqual(abs(start / fps - 0.354), 1 / fps)
            self.assertLess(abs((start - trim) / fps - (0.354 - 0.146)), .00055)

            back_pos = interchange.import_fcp7_xml(out_pos)["tracks"]["audio"]
            self.assertEqual(len(back_pos), 2)
            self.assertEqual([t["role"] for t in back_pos], ["main", "aux"])
            self.assertAlmostEqual(back_pos[1]["offset_sec"], 0.3754, places=4)
            self.assertAlmostEqual(back_pos[1]["source_in_sec"], 0.1668, places=4)
            self.assertAlmostEqual(back_pos[1]["gain_db"], -6.0, places=2)

            # Negative offset on mono A2: merged into source in=8, timeline [0, 64), lone track 3.
            p["media"]["audios"][1]["channels"] = 1
            p["tracks"]["audio"][1].update(offset_sec=-0.25, source_in_sec=0.10)
            out_neg = interchange.export_fcp7_xml(p, Path(tmp) / "dual_neg_mono.xml")
            neg_tracks = ET.parse(out_neg).findall("./sequence/media/audio/track")
            self.assertEqual(len(neg_tracks), 3)
            a2_mono = neg_tracks[2].find("clipitem")
            self.assertEqual([int(a2_mono.findtext(k)) for k in ("start", "end", "in", "out", "duration")],
                             [0, 64, 8, 72, 72])
            self.assertEqual(a2_mono.findtext("sourcetrack/trackindex"), "1")
            self.assertEqual(a2_mono.find("file").get("id"), "file-a-2")
            self.assertEqual(a2_mono.findtext("file/media/audio/channelcount"), "1")
            self.assertEqual(a2_mono.findall("link"), [])
            back_neg = interchange.import_fcp7_xml(out_neg)["tracks"]["audio"]
            self.assertEqual(len(back_neg), 2)
            self.assertEqual(back_neg[1]["offset_sec"], 0.0)
            self.assertAlmostEqual(back_neg[1]["source_in_sec"], 0.3337, places=4)


if __name__ == "__main__":
    unittest.main()
