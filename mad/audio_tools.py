"""Audio waveform peaks, cross-correlation alignment, LUFS loudness matching, and lightweight playback."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import wave

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT.parent / "audio_vendor"), str(ROOT.parent / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np
from imageio_ffmpeg import get_ffmpeg_exe
from scipy.signal import correlate

try:
    import winsound
except ImportError:  # pragma: no cover - non-Windows fallback
    winsound = None

FFMPEG = get_ffmpeg_exe()
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run_ffmpeg_bytes(args: list[str]) -> bytes:
    return subprocess.check_output(
        [FFMPEG, "-nostdin", "-loglevel", "error", *map(str, args)],
        creationflags=FLAGS,
    )


def decode_mono_f32(audio_path: str | Path, sample_rate: int = 8000, max_seconds: float | None = None) -> np.ndarray:
    path = Path(audio_path).resolve(strict=True)
    args: list[str] = ["-i", str(path)]
    if max_seconds is not None and max_seconds > 0:
        args += ["-t", f"{max_seconds:.3f}"]
    args += ["-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "-"]
    raw = _run_ffmpeg_bytes(args)
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype="<f4").copy()


def decode_stereo_i16(audio_path: str | Path, sample_rate: int = 48000) -> np.ndarray:
    path = Path(audio_path).resolve(strict=True)
    raw = _run_ffmpeg_bytes(["-i", str(path), "-ac", "2", "-ar", str(sample_rate), "-f", "s16le", "-"])
    if not raw:
        return np.zeros((0, 2), dtype=np.int16)
    arr = np.frombuffer(raw, dtype="<i2")
    n = len(arr) // 2
    return arr[: n * 2].reshape(n, 2).copy()


def probe_audio_info(audio_path: str | Path) -> dict[str, Any]:
    path = Path(audio_path).resolve(strict=True)
    proc = subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=FLAGS,
    )
    stderr = proc.stderr
    duration = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if m_dur:
        duration = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
    sample_rate = 48000
    m_sr = re.search(r"Audio:.*?(\d+)\s*Hz", stderr)
    if m_sr:
        sample_rate = int(m_sr.group(1))
    channels = 1 if re.search(r"Audio:.*\bmono\b", stderr) else 2
    return {
        "path": str(path),
        "duration_sec": round(duration, 4),
        "sample_rate": sample_rate,
        "channels": channels,
    }


def extract_waveform_peaks(
    audio_path: str | Path,
    bins_per_sec: int = 40,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compute lightweight min/max/rms waveform peaks for fast NLE timeline rendering."""
    path = Path(audio_path).resolve(strict=True)
    stat = path.stat()
    cache_key = hashlib.sha256(f"{path}:{stat.st_size}:{stat.st_mtime_ns}:{bins_per_sec}".encode()).hexdigest()[:16]
    cache_file: Path | None = None
    if cache_dir is not None:
        cdir = Path(cache_dir)
        cdir.mkdir(parents=True, exist_ok=True)
        cache_file = cdir / f"wave_{cache_key}.json"
        if cache_file.is_file():
            try:
                return json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass

    sr = 8000
    samples = decode_mono_f32(path, sample_rate=sr)
    duration_sec = len(samples) / sr if len(samples) else 0.0
    step = max(1, sr // max(1, bins_per_sec))
    n_bins = len(samples) // step
    if n_bins <= 0:
        result = {
            "path": str(path),
            "bins_per_sec": bins_per_sec,
            "duration_sec": round(duration_sec, 4),
            "peaks": [],
            "rms": [],
        }
    else:
        trimmed = samples[: n_bins * step].reshape(n_bins, step)
        peaks = np.max(np.abs(trimmed), axis=1)
        rms = np.sqrt(np.mean(trimmed * trimmed, axis=1))
        result = {
            "path": str(path),
            "bins_per_sec": bins_per_sec,
            "duration_sec": round(duration_sec, 4),
            "peaks": [round(float(v), 4) for v in peaks],
            "rms": [round(float(v), 4) for v in rms],
        }

    if cache_file is not None:
        try:
            cache_file.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
        except OSError:
            pass
    return result


def _normalized_correlate_peak(ref: np.ndarray, target: np.ndarray, max_lag: int) -> tuple[int, float]:
    """Return (lag_samples, normalized_score) where positive lag means target starts AFTER ref t=0."""
    if len(ref) < 16 or len(target) < 16:
        return 0, 0.0
    a = ref.astype(np.float64) - float(np.mean(ref))
    b = target.astype(np.float64) - float(np.mean(target))
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-9 or nb < 1e-9:
        return 0, 0.0
    a /= na
    b /= nb

    # scipy.signal.correlate(a, b, mode='full') has lag k = idx - (len(b) - 1)
    # where a[n] aligns with b[n - k], meaning b starts at timeline position +k relative to a.
    corr = correlate(a, b, mode="full", method="fft")
    center = len(b) - 1
    lo = max(0, center - max_lag)
    hi = min(len(corr), center + max_lag + 1)
    window = corr[lo:hi]
    if len(window) == 0:
        return 0, 0.0
    best_rel = int(np.argmax(np.abs(window)))
    best_idx = lo + best_rel
    lag = best_idx - center
    score = float(abs(window[best_rel]))
    return lag, min(1.0, score)


def align_audio_offset(
    ref_path: str | Path,
    target_path: str | Path,
    max_offset_sec: float = 12.0,
    max_analyze_sec: float = 120.0,
) -> dict[str, Any]:
    """Compute timeline offset of target relative to ref via hybrid PCM + envelope FFT cross-correlation.

    Sign convention:
      offset_sec > 0 -> place target at +offset_sec on the timeline (target starts later than ref, e.g. shorter intro).
      offset_sec < 0 -> target starts earlier than ref (has extra intro silence of abs(offset_sec)).
    """
    sr = 8000
    ref = decode_mono_f32(ref_path, sample_rate=sr, max_seconds=max_analyze_sec)
    tgt = decode_mono_f32(target_path, sample_rate=sr, max_seconds=max_analyze_sec)
    if len(ref) < sr or len(tgt) < sr:
        raise ValueError("音频过短，无法进行波形对齐（至少需要 1 秒）。")

    max_lag = int(round(max_offset_sec * sr))
    lag_pcm, conf_pcm = _normalized_correlate_peak(ref, tgt, max_lag)

    # Envelope fallback / verification (robust across instrumental vs vocals or heavy mastering differences)
    hop = 20  # 400 Hz envelope (2.5 ms resolution)
    env_sr = sr // hop
    n_ref = len(ref) // hop
    n_tgt = len(tgt) // hop
    ref_env = np.sqrt(np.mean(ref[: n_ref * hop].reshape(n_ref, hop) ** 2, axis=1))
    tgt_env = np.sqrt(np.mean(tgt[: n_tgt * hop].reshape(n_tgt, hop) ** 2, axis=1))
    # Use onset emphasis (first-order positive difference + smoothed RMS)
    ref_feat = np.maximum(0.0, np.diff(ref_env, prepend=ref_env[0])) + 0.35 * ref_env
    tgt_feat = np.maximum(0.0, np.diff(tgt_env, prepend=tgt_env[0])) + 0.35 * tgt_env
    lag_env, conf_env = _normalized_correlate_peak(ref_feat, tgt_feat, int(round(max_offset_sec * env_sr)))

    if conf_pcm >= 0.28 and conf_pcm >= conf_env * 0.75:
        offset_sec = lag_pcm / sr
        confidence = conf_pcm
        method = "pcm_xcorr"
    else:
        offset_sec = lag_env / env_sr
        confidence = conf_env
        method = "envelope_xcorr"

    return {
        "ref_path": str(Path(ref_path).resolve()),
        "target_path": str(Path(target_path).resolve()),
        "offset_sec": round(float(offset_sec), 4),
        "offset_ms": round(float(offset_sec) * 1000.0, 1),
        "confidence": round(float(confidence), 4),
        "method": method,
    }


def measure_loudness(audio_path: str | Path) -> dict[str, Any]:
    """Measure integrated loudness (LUFS), LRA (LU), and True Peak (dBTP) using FFmpeg ebur128."""
    path = Path(audio_path).resolve(strict=True)
    proc = subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=FLAGS,
    )
    stderr = proc.stderr
    summary_idx = stderr.rfind("Summary:")
    block = stderr[summary_idx:] if summary_idx != -1 else stderr

    def _parse_val(pattern: str) -> float | None:
        m = re.search(pattern, block)
        if not m:
            return None
        raw = m.group(1).strip()
        if "inf" in raw.lower():
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    lufs = _parse_val(r"\bI:\s*([-+]?\d+(?:\.\d+)?|-?inf)\s*LUFS")
    lra = _parse_val(r"\bLRA:\s*([-+]?\d+(?:\.\d+)?|-?inf)\s*LU")
    true_peak = _parse_val(r"\bPeak:\s*([-+]?\d+(?:\.\d+)?|-?inf)\s*dBFS")
    return {
        "path": str(path),
        "lufs": round(lufs, 2) if lufs is not None else None,
        "lra": round(lra, 2) if lra is not None else None,
        "true_peak_dbtp": round(true_peak, 2) if true_peak is not None else None,
    }


def compute_loudness_match(
    target_lufs: float | None,
    ref_lufs: float | None,
    target_peak_dbtp: float | None = None,
    max_peak_dbtp: float = -1.0,
) -> dict[str, Any]:
    """Compute safe gain (dB) to match target loudness to ref_lufs without exceeding max_peak_dbtp."""
    if target_lufs is None or ref_lufs is None:
        return {
            "desired_gain_db": 0.0,
            "applied_gain_db": 0.0,
            "peak_limited": False,
            "projected_lufs": target_lufs,
            "projected_peak_dbtp": target_peak_dbtp,
        }
    desired = ref_lufs - target_lufs
    applied = desired
    peak_limited = False
    if target_peak_dbtp is not None:
        headroom = max_peak_dbtp - target_peak_dbtp
        if applied > headroom:
            applied = headroom
            peak_limited = True
    applied = max(-24.0, min(24.0, applied))
    return {
        "desired_gain_db": round(desired, 2),
        "applied_gain_db": round(applied, 2),
        "peak_limited": peak_limited,
        "projected_lufs": round(target_lufs + applied, 2),
        "projected_peak_dbtp": round(target_peak_dbtp + applied, 2) if target_peak_dbtp is not None else None,
    }


class AudioPlaybackController:
    """Zero-dependency Windows audio playback for multi-track timeline preview using winsound."""

    SAMPLE_RATE = 48000

    def __init__(self) -> None:
        self._pcm_cache: OrderedDict[tuple[str, int, int], np.ndarray] = OrderedDict()
        self._lock = threading.Lock()
        self._playing = False
        self._start_timeline_sec = 0.0
        self._start_wall = 0.0
        self._play_duration_sec = 0.0
        self._temp_files: list[Path] = []
        self._temp_idx = 0

    @property
    def is_playing(self) -> bool:
        return self._playing

    def _load_pcm(self, path_str: str) -> np.ndarray:
        path = Path(path_str).resolve(strict=True)
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        with self._lock:
            cached = self._pcm_cache.get(key)
            if cached is not None:
                self._pcm_cache.move_to_end(key)
                return cached
        pcm = decode_stereo_i16(path, sample_rate=self.SAMPLE_RATE)
        with self._lock:
            self._pcm_cache[key] = pcm
            while len(self._pcm_cache) > 4:
                self._pcm_cache.popitem(last=False)
        return pcm

    def _next_temp_wav(self) -> Path:
        if len(self._temp_files) < 2:
            fd, name = tempfile.mkstemp(prefix="km_play_", suffix=".wav")
            os.close(fd)
            p = Path(name)
            self._temp_files.append(p)
            return p
        self._temp_idx = (self._temp_idx + 1) % len(self._temp_files)
        return self._temp_files[self._temp_idx]

    def play_from(
        self,
        start_sec: float,
        tracks: list[dict[str, Any]],
        total_duration_sec: float,
    ) -> bool:
        """Mix active audio tracks from start_sec and play asynchronously."""
        self.stop()
        if winsound is None:
            return False

        has_solo = any(bool(t.get("solo")) for t in tracks)
        active = [
            t
            for t in tracks
            if t.get("path")
            and Path(t["path"]).is_file()
            and not t.get("mute")
            and (not has_solo or t.get("solo"))
        ]
        if not active:
            return False

        sr = self.SAMPLE_RATE
        start_sec = max(0.0, float(start_sec))
        remain_sec = max(0.05, float(total_duration_sec) - start_sec)
        n_frames = max(1, round(remain_sec * sr))
        start_frame = round(start_sec * sr)
        sources = []
        for tr in active:
            try:
                pcm = self._load_pcm(tr["path"])
            except Exception:
                continue
            # Offset locates the trimmed clip on the timeline. Never play
            # samples before source_in when previewing a delayed track.
            offset = round(float(tr.get("offset_sec", 0)) * sr)
            trim = max(0, round(float(tr.get("source_in_sec", 0)) * sr))
            end = round(float(tr.get("duration_sec", 0)) * sr) or len(pcm)
            src = trim + max(0, start_frame - offset)
            dst = max(0, offset - start_frame)
            count = min(n_frames - dst, min(end, len(pcm)) - src)
            if count > 0:
                gain = 10.0 ** (float(tr.get("gain_db", 0)) / 20.0)
                sources.append((dst, dst + count, pcm[src:src + count], gain))
        if not sources:
            return False

        # winsound needs a complete WAV. Bound the working buffer rather than
        # truncating playback at the old three-minute boundary.
        wav_path = self._next_temp_wav()
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.setnframes(n_frames)
            block = 5 * sr
            for start in range(0, n_frames, block):
                stop = min(n_frames, start + block)
                mix = np.zeros((stop - start, 2), dtype=np.float32)
                for dst, end, pcm, gain in sources:
                    lo, hi = max(start, dst), min(stop, end)
                    if lo < hi:
                        mix[lo-start:hi-start] += pcm[lo-dst:hi-dst].astype(np.float32) * gain
                np.clip(mix, -32768.0, 32767.0, out=mix)
                wf.writeframesraw(mix.astype("<i2").tobytes())

        winsound.PlaySound(str(wav_path), winsound.SND_FILENAME | winsound.SND_ASYNC)
        self._playing = True
        self._start_timeline_sec = start_sec
        self._start_wall = time.perf_counter()
        self._play_duration_sec = n_frames / sr
        return True

    def current_time(self) -> float:
        if not self._playing:
            return self._start_timeline_sec
        elapsed = time.perf_counter() - self._start_wall
        if elapsed >= self._play_duration_sec:
            self._playing = False
            return self._start_timeline_sec + self._play_duration_sec
        return self._start_timeline_sec + elapsed

    def stop(self) -> None:
        self._playing = False
        if winsound is not None:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except RuntimeError:
                pass

    def cleanup(self) -> None:
        self.stop()
        for p in self._temp_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self._temp_files.clear()
