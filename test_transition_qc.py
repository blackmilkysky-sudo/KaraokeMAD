"""Unit tests for transition_qc (Task F · Post-render Transition & Flash-Frame QC)."""
from __future__ import annotations

from fractions import Fraction
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import transition_qc as tq


def _solid(rgb: tuple[int, int, int], h: int = 90, w: int = 160) -> np.ndarray:
    arr = np.empty((h, w, 3), dtype=np.uint8)
    arr[:, :] = rgb
    return arr


def _blend(a: np.ndarray, b: np.ndarray, alpha: float) -> np.ndarray:
    return np.clip(a.astype(np.float32) * (1.0 - alpha) + b.astype(np.float32) * alpha, 0, 255).astype(np.uint8)


def _make_project(clips: list[dict], fps_num: int = 24000, fps_den: int = 1001) -> dict:
    return {
        "schema": "utatsumugi.timeline.v1",
        "fps": {"num": fps_num, "den": fps_den},
        "tracks": {"video": [{"id": "V1", "muted": False, "clips": clips}]},
    }


def _reader_from_timeline(frames: list[np.ndarray]):
    def _read(start: int, count: int) -> list[np.ndarray]:
        return frames[max(0, start) : max(0, start) + count]

    return _read


class TestTransitionQC(unittest.TestCase):
    def test_hard_cut_duplicate_group_must_match_actual_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "0123456789abcdef.mp4"
            source.touch()
            source.with_name(".mad-cache").touch()
            project = {"media": {"videos": [{"path": str(source), "fps": 24000 / 1001}]}}
            clip = {"source": 0, "frame": 123, "effect": "cut"}
            a, b, c = (_solid(color) for color in [(150,55,60),(40,170,65),(50,70,170)])
            frames = [a] * 4 + [b] * 3 + [c] * 2
            hits = [{"category": "stray_frame", "output_frame": f} for f in range(93,96)]

            def check():
                return tq._verify_repeated_cut_frame(project, clip, Fraction(60), 93, frames, 89, hits)

            with patch.object(tq, "_decode_window_ffmpeg", return_value=[b]) as read:
                self.assertEqual(check(), [])
                read.assert_called_once_with(source, Fraction(24000,1001), 123, 1)
                frames[5] = a
                self.assertEqual(check(), hits)
                frames[5] = b
                read.return_value = [c]
                self.assertEqual(check(), hits)
                read.side_effect = RuntimeError("offline")
                self.assertEqual(check(), hits)
                source.with_name(".mad-cache").unlink()
                read.reset_mock()
                self.assertEqual(check(), hits)
                read.assert_not_called()

    def test_slow_fade_vs_black_frame_before_dim_scene(self):
        self.assertTrue(tq._is_smooth_black_fade([0,4.2,7.1,11.6], into_black=False))
        self.assertFalse(tq._is_smooth_black_fade([0,11.6,11.6,11.6], into_black=False))

    def test_fractional_fps_mapping_avoids_cumulative_drift(self) -> None:
        proj_fps = Fraction(24000, 1001)
        out_fps = Fraction(60, 1)
        # 150 clips each 23 timeline frames -> total 3450 frames
        # Naive per-clip round(23 * 60 / 23.976) = 58 * 150 = 8700 frames (drifts by 66 frames!)
        # Exact absolute mapping: round(3450 * 1001 / 24000 * 60) = round(8633.625) = 8634
        sec, out_f = tq.map_timeline_frame_to_output(3450, proj_fps, out_fps)
        self.assertEqual(out_f, 8634)
        self.assertAlmostEqual(sec, 3450 * 1001 / 24000, places=6)

    def test_clean_hard_cut_A_to_B_zero_findings_and_no_empty_sheet(self) -> None:
        A = _solid((40, 110, 220))
        B = _solid((220, 90, 50))
        frames = [A] * 60 + [B] * 60
        proj = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            sheet_path = Path(tmp) / "should_not_exist.png"
            report = tq.inspect_transitions(
                proj,
                frame_reader=_reader_from_timeline(frames),
                video_meta={"fps": 60, "frame_count": len(frames), "vfr": False},
                sheet=sheet_path,
            )
            self.assertEqual(report["finding_count"], 0)
            self.assertEqual(report["findings"], [])
            self.assertEqual(report["sheet"], "")
            self.assertFalse(sheet_path.exists())

    def test_flashback_A_B_A_B_and_sheet_creation(self) -> None:
        A = _solid((30, 100, 210))
        B = _solid((210, 80, 40))
        # Boundary at output frame 60: ... A A B A B B ... (A->B->A->B flashback at F61!)
        frames = [A] * 60 + [B, A] + [B] * 58
        proj = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            sheet_path = Path(tmp) / "[検証] 夢見鳥" / "flashback.png"
            report = tq.inspect_transitions(
                proj,
                frame_reader=_reader_from_timeline(frames),
                video_meta={"fps": 60, "frame_count": len(frames), "vfr": False},
                sheet=sheet_path,
            )
            self.assertEqual(report["finding_count"], 1)
            hit = report["findings"][0]
            self.assertEqual(hit["clip_id"], "c002")
            self.assertEqual(hit["category"], "flashback")
            self.assertEqual(hit["output_frame"], 61)
            self.assertEqual(hit["confidence"], "high")
            self.assertTrue(sheet_path.is_file())
            self.assertGreater(sheet_path.stat().st_size, 0)

            # Refuses to overwrite existing sheet
            with self.assertRaises(FileExistsError):
                tq.inspect_transitions(
                    proj,
                    frame_reader=_reader_from_timeline(frames),
                    video_meta={"fps": 60, "frame_count": len(frames), "vfr": False},
                    sheet=sheet_path,
                )

    def test_single_black_frame_and_stray_frame(self) -> None:
        A = _solid((40, 120, 210))
        B = _solid((210, 140, 50))
        K = _solid((2, 2, 2))
        C = _solid((30, 230, 40))  # foreign third shot (high residual from A..B line)

        frames_black = [A] * 59 + [K] + [B] * 60
        proj = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        rep1 = tq.inspect_transitions(
            proj,
            frame_reader=_reader_from_timeline(frames_black),
            video_meta={"fps": 60, "frame_count": len(frames_black), "vfr": False},
        )
        self.assertTrue(any(f["category"] == "black_frame" and f["output_frame"] == 59 for f in rep1["findings"]))

        frames_stray = [A] * 59 + [C] + [B] * 60
        rep2 = tq.inspect_transitions(
            proj,
            frame_reader=_reader_from_timeline(frames_stray),
            video_meta={"fps": 60, "frame_count": len(frames_stray), "vfr": False},
        )
        self.assertTrue(any(f["category"] == "stray_frame" and f["output_frame"] == 59 for f in rep2["findings"]))

    def test_expected_flash_white_dissolve_and_fade_not_falsely_flagged(self) -> None:
        A = _solid((40, 100, 200))
        B = _solid((200, 80, 60))
        W = _solid((254, 254, 254))
        # Expected flash effect: white flash tapering into B -> 0 findings
        frames_flash = [A] * 60 + [W, _blend(W, B, 0.4), _blend(W, B, 0.8)] + [B] * 57
        proj_flash = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "flash"},
            ],
            fps_num=24,
            fps_den=1,
        )
        rep_flash = tq.inspect_transitions(
            proj_flash,
            frame_reader=_reader_from_timeline(frames_flash),
            video_meta={"fps": 60, "frame_count": len(frames_flash), "vfr": False},
        )
        self.assertEqual(rep_flash["finding_count"], 0)

        # Same white frame on a normal hard-cut MUST be flagged as white_frame
        proj_cut = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        rep_cut = tq.inspect_transitions(
            proj_cut,
            frame_reader=_reader_from_timeline(frames_flash),
            video_meta={"fps": 60, "frame_count": len(frames_flash), "vfr": False},
        )
        self.assertTrue(any(f["category"] == "white_frame" for f in rep_cut["findings"]))

        # Smooth dissolve -> 0 findings
        frames_dis = [A] * 59 + [_blend(A, B, 0.25), _blend(A, B, 0.5), _blend(A, B, 0.75)] + [B] * 58
        proj_dis = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "dissolve", "transition_in": 4},
            ],
            fps_num=24,
            fps_den=1,
        )
        rep_dis = tq.inspect_transitions(
            proj_dis,
            frame_reader=_reader_from_timeline(frames_dis),
            video_meta={"fps": 60, "frame_count": len(frames_dis), "vfr": False},
        )
        self.assertEqual(rep_dis["finding_count"], 0)

    def test_short_tail_and_vfr_warning(self) -> None:
        A = _solid((50, 120, 210))
        B = _solid((200, 90, 50))
        # Expected 120 frames (2.0s @ 60fps), but video ends early at 96 frames!
        frames = [A] * 60 + [B] * 36
        proj = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        rep = tq.inspect_transitions(
            proj,
            frame_reader=_reader_from_timeline(frames),
            video_meta={"fps": 60, "frame_count": len(frames), "vfr": True},
        )
        self.assertTrue(rep["vfr"])
        self.assertTrue(any("可变帧率" in w for w in rep["warnings"]))
        self.assertTrue(any(f["category"] == "short_tail" and f["clip_id"] == "c002" for f in rep["findings"]))

    def test_real_ffmpeg_decode_and_cli(self) -> None:
        ff = tq._resolve_ffmpeg()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "[テスト] 转场 验收"
            work.mkdir(parents=True, exist_ok=True)
            mp4 = work / "synth_60fps.mp4"
            proj_path = work / "mad_project.json"
            sheet_path = work / "qc_sheet.png"

            # Synthesize a tiny 2.0s 60fps MP4 via rawvideo pipe with a 1-frame black glitch at F60
            w, h = 160, 90
            A = _solid((40, 110, 220), h, w)
            B = _solid((220, 95, 55), h, w)
            K = _solid((0, 0, 0), h, w)
            seq = [A] * 60 + [K] + [B] * 59
            raw_bytes = b"".join(f.tobytes() for f in seq)
            proc = subprocess.run(
                [
                    ff,
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-s",
                    f"{w}x{h}",
                    "-r",
                    "60",
                    "-i",
                    "pipe:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-crf",
                    "10",
                    "-pix_fmt",
                    "yuv420p",
                    str(mp4),
                ],
                input=raw_bytes,
                capture_output=True,
                creationflags=tq._CREATE_NO_WINDOW,
                timeout=30,
                check=True,
            )
            self.assertEqual(proc.returncode, 0)

            proj = _make_project(
                [
                    {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                    {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
                ],
                fps_num=24,
                fps_den=1,
            )
            proj_path.write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")

            # Test CLI --help
            hproc = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(tq.__file__).resolve()), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                creationflags=tq._CREATE_NO_WINDOW,
                timeout=15,
            )
            self.assertEqual(hproc.returncode, 0)
            self.assertIn("--sheet", hproc.stdout)

            # Test CLI actual run with Chinese/Japanese/brackets path & JSON stdout
            cproc = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(tq.__file__).resolve()),
                    str(proj_path),
                    str(mp4),
                    "--sheet",
                    str(sheet_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                creationflags=tq._CREATE_NO_WINDOW,
                timeout=30,
            )
            self.assertEqual(cproc.returncode, 0, cproc.stderr)
            out = json.loads(cproc.stdout)
            self.assertEqual(out["output_fps"], "60/1")
            self.assertGreaterEqual(out["finding_count"], 1)
            self.assertTrue(any(f["category"] == "black_frame" for f in out["findings"]))
            self.assertTrue(sheet_path.is_file())

    def test_non_integer_cut_dissolve_bounds_and_short_clip_cap(self) -> None:
        # Hand-computed exact timeline for proj_fps=24000/1001 -> out_fps=60/1
        # (ratio = 60 / (24000/1001) = 1001/400 = 2.5025):
        # - c001: [0, 37)   -> cut k=37 at 37*1001/24000 = 1.543208s -> round(92.5925) = F93
        # - c002: [37, 73), dissolve transition_in=8 -> round(8*1001/400)=20 frames
        #   (cap = int(min(37,36)*1001/800) = 45 -> effective 20 frames):
        #   first blended F93, last blended F112, first pure incoming frame F113.
        #   End k=73 at 73*1001/24000 = 3.044708s -> round(182.6825) = F183.
        # - c003: [73, 79), short clip length=6, dissolve transition_in=12 (unclamped 30):
        #   capped by int(min(36,6)*1001/800) = int(7.5075) = 7 frames:
        #   first blended F183, last blended F189, first pure incoming frame F190.
        #   End k=79 at 79*1001/24000 = 3.294958s -> round(197.6975) = F198.
        # - c004: [79, 99), hard cut -> end k=99 -> round(99*1001/400) = round(247.7475) = F248.
        h, w = 24, 32
        A = _solid((30, 80, 220), h, w)
        B = _solid((220, 60, 40), h, w)
        C = _solid((40, 200, 60), h, w)
        D = _solid((210, 190, 40), h, w)
        G = _solid((230, 30, 230), h, w)

        base_frames = (
            [A] * 93
            + [_blend(A, B, (i + 1) / 21.0) for i in range(20)]  # F93..F112
            + [B] * 70                                            # F113..F182
            + [_blend(B, C, (i + 1) / 8.0) for i in range(7)]    # F183..F189 (capped)
            + [C] * 8                                             # F190..F197
            + [D] * 50                                            # F198..F247
        )
        self.assertEqual(len(base_frames), 248)

        proj = _make_project(
            [
                {"id": "c001", "start": 0, "length": 37, "effect": "cut"},
                {"id": "c002", "start": 37, "length": 36, "effect": "dissolve", "transition_in": 8},
                {"id": "c003", "start": 73, "length": 6, "effect": "dissolve", "transition_in": 12},
                {"id": "c004", "start": 79, "length": 20, "effect": "cut"},
            ],
            fps_num=24000,
            fps_den=1001,
        )

        # Clean timeline: verify exact hand-computed window ranges and zero findings.
        reads: list[tuple[int, int]] = []

        def _tracking_reader(seq: list[np.ndarray]):
            def _read(start: int, count: int) -> list[np.ndarray]:
                reads.append((start, count))
                return seq[max(0, start) : max(0, start) + count]

            return _read

        rep = tq.inspect_transitions(
            proj,
            window=4,
            frame_reader=_tracking_reader(base_frames),
            video_meta={"fps": Fraction(60, 1), "frame_count": 248, "vfr": False},
        )
        self.assertEqual(rep["expected_frames"], 248)
        self.assertEqual(rep["checked_boundaries"], 3)
        self.assertEqual(rep["finding_count"], 0, rep["findings"])
        self.assertEqual(rep["warnings"], [])
        # c002 window F89..F117 (29 frames), c003 capped window F179..F194 (16 frames), c004 F194..F202 (9 frames)
        self.assertIn((89, 29), reads)
        self.assertIn((179, 16), reads)
        self.assertIn((194, 9), reads)

        # Wider window=8 must clamp c003 right bound at curr_end_out-1 = F197 (never bleeding into c004 @ F198).
        reads_wide: list[tuple[int, int]] = []

        def _wide_reader(start: int, count: int) -> list[np.ndarray]:
            reads_wide.append((start, count))
            return base_frames[max(0, start) : max(0, start) + count]

        rep_wide = tq.inspect_transitions(
            proj,
            window=8,
            frame_reader=_wide_reader,
            video_meta={"fps": Fraction(60, 1), "frame_count": 248, "vfr": False},
        )
        self.assertEqual(rep_wide["checked_boundaries"], 3)
        self.assertEqual(rep_wide["finding_count"], 0, rep_wide["findings"])
        self.assertIn((175, 23), reads_wide)  # F175..F197 clamped at 197 (count=23)

        # Inject a single-frame foreign glitch at first blended (F93), last blended (F112),
        # first post-dissolve pure frame (F113), and short-clip-capped last blended frame (F189).
        for glitch_frame, exp_clip, exp_cut in (
            (93, "c002", 93),
            (112, "c002", 93),
            (113, "c002", 93),
            (189, "c003", 183),
        ):
            mutated = list(base_frames)
            mutated[glitch_frame] = G
            bad = tq.inspect_transitions(
                proj,
                window=4,
                frame_reader=_reader_from_timeline(mutated),
                video_meta={"fps": Fraction(60, 1), "frame_count": 248, "vfr": False},
            )
            hits = [
                f for f in bad["findings"]
                if f["clip_id"] == exp_clip
                and f["output_frame"] == glitch_frame
                and f["expected_cut_frame"] == exp_cut
                and f["category"] == "stray_frame"
                and f["confidence"] == "high"
            ]
            self.assertEqual(len(hits), 1, f"F{glitch_frame}: {bad['findings']}")

    def test_static_frames_smooth_black_fade_and_single_frame_anomalies(self) -> None:
        h, w = 24, 32
        A = _solid((60, 120, 180), h, w)
        K = _solid((2, 2, 2), h, w)
        proj_cut = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        meta = {"fps": Fraction(60, 1), "frame_count": 120, "vfr": False}

        # 1. Legal static hold and legal all-black hold produce zero findings.
        for label, seq in (("static_hold", [A] * 120), ("black_hold", [K] * 120)):
            rep = tq.inspect_transitions(proj_cut, frame_reader=_reader_from_timeline(seq), video_meta=meta)
            self.assertEqual(rep["checked_boundaries"], 1, label)
            self.assertEqual(rep["finding_count"], 0, f"{label}: {rep['findings']}")
            self.assertEqual(rep["warnings"], [], label)

        for color in [(128,128,128), (190,70,90)]:
            seq = [A] * 60 + [_solid(color,h,w)] + [A] * 59
            rep = tq.inspect_transitions(proj_cut, frame_reader=_reader_from_timeline(seq), video_meta=meta)
            self.assertEqual([(f["category"], f["output_frame"]) for f in rep["findings"]],
                             [("stray_frame", 60)])

        # Single-frame black glitch inside a static hold IS detected at F60.
        static_glitch = [A] * 60 + [K] + [A] * 59
        rep_sg = tq.inspect_transitions(
            proj_cut, frame_reader=_reader_from_timeline(static_glitch), video_meta=meta
        )
        self.assertTrue(
            any(f["category"] == "black_frame" and f["output_frame"] == 60 and f["confidence"] == "high"
                for f in rep_sg["findings"]),
            rep_sg["findings"],
        )

        # 2. Dark-to-bright fade_in (A luma=40 -> B luma=160, different hues) must not false-flag,
        # whereas the identical frames on a hard cut must flag black_frame / stray_frame.
        A_dark = _solid((5, 10, 105), h, w)
        B_bright = _solid((240, 210, 30), h, w)
        K0 = _solid((0, 0, 0), h, w)
        fade_in_seq = (
            [A_dark] * 60
            + [_solid((4, 4, 4), h, w), _blend(K0, B_bright, 0.45), _blend(K0, B_bright, 0.75)]
            + [B_bright] * 57
        )
        proj_fade_in = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "fade_in"},
            ],
            fps_num=24,
            fps_den=1,
        )
        rep_fi = tq.inspect_transitions(
            proj_fade_in, frame_reader=_reader_from_timeline(fade_in_seq), video_meta=meta
        )
        self.assertEqual(rep_fi["checked_boundaries"], 1)
        self.assertEqual(rep_fi["finding_count"], 0, rep_fi["findings"])
        self.assertEqual(rep_fi["warnings"], [])

        rep_fi_as_cut = tq.inspect_transitions(
            proj_cut, frame_reader=_reader_from_timeline(fade_in_seq), video_meta=meta
        )
        self.assertTrue(
            any(f["category"] == "black_frame" and f["output_frame"] == 60 and f["confidence"] == "high"
                for f in rep_fi_as_cut["findings"]),
            rep_fi_as_cut["findings"],
        )
        self.assertTrue(
            any(f["category"] == "stray_frame" and f["output_frame"] == 61 and f["confidence"] == "high"
                for f in rep_fi_as_cut["findings"]),
            rep_fi_as_cut["findings"],
        )

        # 3. Natural smooth black fade at tail (luma 38->25->13->3) vs abrupt single-frame black tail.
        B = _solid((180, 90, 50), h, w)
        smooth_tail_seq = (
            [A] * 60
            + [B] * 56
            + [_solid((v, v, v), h, w) for v in (38, 25, 13, 3)]
        )
        rep_st = tq.inspect_transitions(
            proj_cut, frame_reader=_reader_from_timeline(smooth_tail_seq), video_meta=meta
        )
        self.assertEqual(rep_st["finding_count"], 0, rep_st["findings"])
        self.assertEqual(rep_st["warnings"], [])

        abrupt_tail_seq = [A] * 60 + [B] * 59 + [K]
        rep_at = tq.inspect_transitions(
            proj_cut, frame_reader=_reader_from_timeline(abrupt_tail_seq), video_meta=meta
        )
        self.assertTrue(
            any(f["category"] == "black_frame" and f["output_frame"] == 119 and f["confidence"] == "high"
                for f in rep_at["findings"]),
            rep_at["findings"],
        )

        # 4. Opening head: smooth fade out of black (3->13->25->38) passes, abrupt F0 black fails.
        smooth_head_seq = [_solid((v, v, v), h, w) for v in (3, 13, 25, 38)] + [A] * 56 + [B] * 60
        rep_sh = tq.inspect_transitions(
            proj_cut, frame_reader=_reader_from_timeline(smooth_head_seq), video_meta=meta
        )
        self.assertEqual(rep_sh["finding_count"], 0, rep_sh["findings"])

        abrupt_head_seq = [K] + [A] * 59 + [B] * 60
        rep_ah = tq.inspect_transitions(
            proj_cut, frame_reader=_reader_from_timeline(abrupt_head_seq), video_meta=meta
        )
        self.assertTrue(
            any(f["category"] == "black_frame" and f["output_frame"] == 0 and f["confidence"] == "high"
                for f in rep_ah["findings"]),
            rep_ah["findings"],
        )

    def test_insufficient_window_marked_inconclusive_not_clean_pass(self) -> None:
        h, w = 24, 32
        A = _solid((40, 100, 210), h, w)
        B = _solid((210, 95, 50), h, w)
        full_seq = [A] * 60 + [B] * 60
        proj_cut = _make_project(
            [
                {"id": "c001", "start": 0, "length": 24, "effect": "cut"},
                {"id": "c002", "start": 24, "length": 24, "effect": "cut"},
            ],
            fps_num=24,
            fps_den=1,
        )
        meta = {"fps": Fraction(60, 1), "frame_count": 120, "vfr": False}

        # Complete-window clean pass baseline: checked_boundaries == 1, warnings == [].
        clean = tq.inspect_transitions(proj_cut, frame_reader=_reader_from_timeline(full_seq), video_meta=meta)
        self.assertEqual(clean["checked_boundaries"], 1)
        self.assertTrue(clean["coverage_complete"])
        self.assertEqual(clean["finding_count"], 0)
        self.assertEqual(clean["warnings"], [])

        # 1. Boundary decode returns only 2 frames: must NOT count as checked or fabricate a finding.
        def _short_boundary_reader(start: int, count: int) -> list[np.ndarray]:
            if start == 56:
                return full_seq[56:58]
            return full_seq[max(0, start) : max(0, start) + count]

        short_bnd = tq.inspect_transitions(proj_cut, frame_reader=_short_boundary_reader, video_meta=meta)
        self.assertEqual(short_bnd["checked_boundaries"], 0)
        self.assertFalse(short_bnd["coverage_complete"])
        self.assertEqual(short_bnd["finding_count"], 0)
        self.assertTrue(
            any("c002" in msg and "窗口不足" in msg for msg in short_bnd["warnings"]),
            short_bnd["warnings"],
        )

        # 2. Video ends mid-dissolve (F0..F104 vs dissolve F93..F112, first pure B F113):
        # boundary cannot be counted as checked and emits an explicit insufficient-window warning.
        proj_dis = _make_project(
            [
                {"id": "c001", "start": 0, "length": 37, "effect": "cut"},
                {"id": "c002", "start": 37, "length": 36, "effect": "dissolve", "transition_in": 8},
            ],
            fps_num=24000,
            fps_den=1001,
        )
        truncated_dis = [A] * 93 + [_blend(A, B, (i + 1) / 21.0) for i in range(12)]  # 105 frames only
        rep_trunc = tq.inspect_transitions(
            proj_dis,
            frame_reader=_reader_from_timeline(truncated_dis),
            video_meta={"fps": Fraction(60, 1), "frame_count": 105, "vfr": False},
        )
        self.assertEqual(rep_trunc["expected_frames"], 183)
        self.assertEqual(rep_trunc["checked_boundaries"], 0)
        self.assertTrue(
            any("c002" in msg and "窗口不足" in msg for msg in rep_trunc["warnings"]),
            rep_trunc["warnings"],
        )
        self.assertTrue(any(f["category"] == "short_tail" for f in rep_trunc["findings"]))

        # 3. Tail decode returns < 2 frames: warning explicitly flags tail could not be verified.
        def _short_tail_reader(start: int, count: int) -> list[np.ndarray]:
            if start >= 116:
                return full_seq[start : start + 1]
            return full_seq[max(0, start) : max(0, start) + count]

        short_tail_win = tq.inspect_transitions(proj_cut, frame_reader=_short_tail_reader, video_meta=meta)
        self.assertEqual(short_tail_win["checked_boundaries"], 1)
        self.assertEqual(short_tail_win["finding_count"], 0)
        self.assertTrue(
            any("片尾" in msg and "窗口不足" in msg for msg in short_tail_win["warnings"]),
            short_tail_win["warnings"],
        )


if __name__ == "__main__":
    unittest.main()
