"""Unit tests for audio_drift (Task I · Full-Song Audio Sync Drift Diagnostics)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave

import numpy as np

import audio_drift as ad


def _make_rich_signal(duration_sec: float, sr: int = 8000, seed: int = 42) -> np.ndarray:
    """Deterministic broadband non-periodic musical-like test signal (irregular note bursts + FM + noise)."""
    rng = np.random.default_rng(seed)
    n = int(round(duration_sec * sr))
    t = np.arange(n, dtype=np.float64) / sr
    carrier = 0.25 * np.sin(2.0 * np.pi * (180.0 * t + 14.0 * t * t))
    noise = rng.standard_normal(n) * 0.22
    # Irregular non-periodic rhythmic phrase envelope (like real vocals/drums)
    env = np.full(n, 0.12, dtype=np.float64)
    pos = int(0.05 * sr)
    while pos < n:
        dur_s = rng.uniform(0.09, 0.42)
        amp = rng.uniform(0.25, 1.0)
        seg_n = min(n - pos, max(16, int(dur_s * sr)))
        decay = np.exp(-np.linspace(0.0, 3.2, seg_n))
        env[pos : pos + seg_n] = np.maximum(env[pos : pos + seg_n], amp * decay)
        pos += int(rng.uniform(0.11, 0.55) * sr)
    sig = (carrier + noise) * env
    return np.clip(sig, -0.95, 0.95).astype(np.float32)


def _write_wav_i16(path: Path, samples: np.ndarray, sr: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(samples * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class TestAudioDrift(unittest.TestCase):
    def test_fixed_advance_and_delay_sign_convention(self) -> None:
        sr = 8000
        ref = _make_rich_signal(12.0, sr=sr, seed=1)

        # Target AHEAD by 150ms (starts 150ms earlier -> needs +150ms adelay)
        shift = int(round(0.150 * sr))
        tgt_ahead = np.concatenate([ref[shift:], np.zeros(shift, dtype=np.float32)])
        rep_ahead = ad.analyze_drift_arrays(ref, tgt_ahead, sample_rate=sr, window_count=5, max_offset_sec=2.0)
        self.assertEqual(rep_ahead["classification"], "fixed_offset")
        self.assertIsNotNone(rep_ahead["median_offset_ms"])
        self.assertAlmostEqual(rep_ahead["median_offset_ms"], 150.0, delta=6.0)

        # Target DELAYED by 220ms (extra 220ms intro -> needs -220ms atrim)
        delay = int(round(0.220 * sr))
        tgt_late = np.concatenate([np.zeros(delay, dtype=np.float32), ref[:-delay]])
        rep_late = ad.analyze_drift_arrays(ref, tgt_late, sample_rate=sr, window_count=5, max_offset_sec=2.0)
        self.assertEqual(rep_late["classification"], "fixed_offset")
        self.assertAlmostEqual(rep_late["median_offset_ms"], -220.0, delta=6.0)

    def test_gradual_drift_slight_stretch(self) -> None:
        sr = 8000
        dur = 20.0
        ref = _make_rich_signal(dur, sr=sr, seed=2)
        # Stretch target by +1.0% (1.01x slower -> drifts by -10 ms/s, ~ -200ms over 20s)
        stretch = 1.01
        n_tgt = int(round(len(ref) * stretch))
        idx = np.linspace(0, len(ref) - 1, n_tgt, dtype=np.float64)
        tgt = np.interp(idx, np.arange(len(ref), dtype=np.float64), ref.astype(np.float64)).astype(np.float32)

        rep = ad.analyze_drift_arrays(ref, tgt, sample_rate=sr, window_count=5, max_offset_sec=2.0)
        self.assertEqual(rep["classification"], "gradual_drift")
        self.assertGreaterEqual(rep["reliable_windows"], 4)
        self.assertLess(rep["drift_rate_ms_per_sec"], -7.0)
        self.assertGreater(rep["drift_rate_ms_per_sec"], -13.0)
        self.assertLess(rep["estimated_cumulative_drift_ms"], -140.0)

    def test_intro_difference_and_local_splice_insertion(self) -> None:
        sr = 8000
        ref = _make_rich_signal(20.0, sr=sr, seed=3)

        # 1. Intro difference: first 5.0s replaced by unrelated audio + global -100ms delay
        unrelated = _make_rich_signal(5.0, sr=sr, seed=99)
        delay = int(round(0.100 * sr))
        tgt_intro = np.concatenate([np.zeros(delay, dtype=np.float32), ref[:-delay]]).copy()
        tgt_intro[: len(unrelated)] = unrelated
        rep_intro = ad.analyze_drift_arrays(ref, tgt_intro, sample_rate=sr, window_count=5, max_offset_sec=2.0)
        self.assertEqual(rep_intro["classification"], "fixed_offset")
        self.assertAlmostEqual(rep_intro["median_offset_ms"], -100.0, delta=8.0)
        self.assertFalse(rep_intro["windows"][0]["reliable"])  # Different intro skipped!

        # 2. Local splice insertion: insert 400ms extra audio at t=10.0s
        cut = int(round(10.0 * sr))
        insert = _make_rich_signal(0.400, sr=sr, seed=77)
        tgt_splice = np.concatenate([ref[:cut], insert, ref[cut:]])
        rep_splice = ad.analyze_drift_arrays(ref, tgt_splice, sample_rate=sr, window_count=6, max_offset_sec=2.0)
        self.assertEqual(rep_splice["classification"], "local_splice")
        self.assertIsNotNone(rep_splice["splice_jump_ms"])
        self.assertAlmostEqual(rep_splice["splice_jump_ms"], -400.0, delta=15.0)
        self.assertIsNotNone(rep_splice["splice_between_sec"])

    def test_silence_and_repetitive_beat_ambiguity_are_inconclusive(self) -> None:
        sr = 8000
        # Pure silence -> all windows skipped_silence -> inconclusive
        zeros = np.zeros(sr * 10, dtype=np.float32)
        rep_sil = ad.analyze_drift_arrays(zeros, zeros, sample_rate=sr, window_count=4)
        self.assertEqual(rep_sil["classification"], "inconclusive")
        self.assertEqual(rep_sil["reliable_windows"], 0)
        self.assertTrue(all(w["status"] == "skipped_silence" for w in rep_sil["windows"]))

        # Strictly periodic metronome click every 0.5s -> multi-peak ambiguity skipped -> inconclusive
        period = int(0.5 * sr)
        one_beat = np.zeros(period, dtype=np.float32)
        one_beat[:80] = np.sin(np.linspace(0, 20 * np.pi, 80, dtype=np.float32)) * 0.8
        loop = np.tile(one_beat, 20)
        rep_rep = ad.analyze_drift_arrays(loop, loop, sample_rate=sr, window_count=4, max_offset_sec=1.5)
        self.assertEqual(rep_rep["classification"], "inconclusive")
        self.assertTrue(any(w["status"] == "skipped_ambiguous" for w in rep_rep["windows"]))

    def test_different_sample_rates_real_ffmpeg_and_cli_readonly(self) -> None:
        # 44.1 kHz reference vs 48 kHz target delayed by 125ms (under 8s!)
        sr_ref = 44100
        sr_tgt = 48000
        dur = 7.0
        ref_44 = _make_rich_signal(dur, sr=sr_ref, seed=11)
        # Resample to 48 kHz and prepend 125ms silence
        t_ref = np.linspace(0.0, dur, len(ref_44), endpoint=False)
        t_tgt = np.linspace(0.0, dur, int(round(dur * sr_tgt)), endpoint=False)
        base_48 = np.interp(t_tgt, t_ref, ref_44.astype(np.float64)).astype(np.float32)
        pad = np.zeros(int(round(0.125 * sr_tgt)), dtype=np.float32)
        tgt_48 = np.concatenate([pad, base_48])[: len(base_48)]

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "[音軌] 夢見鳥 drift"
            ref_wav = work / "ref_44k.wav"
            tgt_wav = work / "tgt_48k.wav"
            _write_wav_i16(ref_wav, ref_44, sr_ref)
            _write_wav_i16(tgt_wav, tgt_48, sr_tgt)
            ref_before = ref_wav.read_bytes()
            tgt_before = tgt_wav.read_bytes()

            # CLI --help
            h = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(ad.__file__).resolve()), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(h.returncode, 0)
            self.assertIn("--windows", h.stdout)

            # CLI real run
            c = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(ad.__file__).resolve()),
                    str(ref_wav),
                    str(tgt_wav),
                    "--windows",
                    "4",
                    "--max-offset",
                    "1.5",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(c.returncode, 0, c.stderr)
            out = json.loads(c.stdout)
            self.assertEqual(out["classification"], "fixed_offset")
            self.assertAlmostEqual(out["median_offset_ms"], -125.0, delta=8.0)

            # Audio files strictly untouched
            self.assertEqual(ref_wav.read_bytes(), ref_before)
            self.assertEqual(tgt_wav.read_bytes(), tgt_before)


if __name__ == "__main__":
    unittest.main()
