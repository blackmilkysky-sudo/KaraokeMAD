"""Full-song audio sync drift diagnostics (Task I · audio_drift).

Read-only diagnostic tool extending Step 2 fixed-offset checks to determine whether a
target audio track remains synchronized across the middle and end of a song:
- Evaluates local delay and reliability across >= 3 dispersed windows using strictly 1D
  windowed FFT normalized cross-correlation (never allocates a full-length 2D matrix).
- Uses the exact same sign convention as ``mad/audio_tools.py`` and ``delivery.py``:
  - ``offset_ms > 0``: target runs ahead of reference (needs ``+offset`` leading silence / ``adelay``).
  - ``offset_ms < 0``: target lags reference / has extra intro (needs ``abs(offset)`` trimmed / ``atrim``).
- Skips silent windows, repetitive-beat multi-peak ambiguities, and non-overlapping zones.
- Classifies into ``fixed_offset``, ``gradual_drift``, ``local_splice``, or ``inconclusive``.
- Pure diagnostic only: NEVER alters audio files or writes project sync settings.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable

import numpy as np
from scipy.signal import correlate

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "audio_vendor"), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULT_SR = 8000


def _resolve_ffmpeg() -> str:
    import workflow_state as ws

    return ws.resolve_ffmpeg(required=True)


def decode_mono_float32(audio_path: str | Path, sample_rate: int = DEFAULT_SR) -> np.ndarray:
    """Decode any audio file into mono float32 at ``sample_rate`` via bundled FFmpeg."""
    path = Path(audio_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到音频文件：{path}")
    ff = _resolve_ffmpeg()
    proc = subprocess.run(
        [
            ff,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(int(sample_rate)),
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        creationflags=_CREATE_NO_WINDOW,
        timeout=120,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"音频解码失败（{path.name}）：{err[:240]}")
    if not proc.stdout:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(proc.stdout, dtype="<f4").copy()


def _sliding_norm_xcorr(ref_win: np.ndarray, tgt_search: np.ndarray) -> np.ndarray:
    """1D FFT normalized sliding correlation of ``ref_win`` inside ``tgt_search`` (valid mode).

    Returns array ``corr`` of length ``len(tgt_search) - len(ref_win) + 1`` where
    ``corr[p]`` is the normalized cosine similarity between ``ref_win`` and ``tgt_search[p : p+L]``.
    """
    L = len(ref_win)
    M = len(tgt_search)
    if L < 16 or M < L:
        return np.zeros(0, dtype=np.float64)

    r = ref_win.astype(np.float64) - float(np.mean(ref_win))
    r_energy = float(np.dot(r, r))
    if r_energy < 1e-12:
        return np.zeros(0, dtype=np.float64)

    t = tgt_search.astype(np.float64)
    # Zero-mean local sliding energy via cumulative sums in O(M)
    c1 = np.concatenate(([0.0], np.cumsum(t)))
    c2 = np.concatenate(([0.0], np.cumsum(t * t)))
    win_sum = c1[L:] - c1[:-L]
    win_sq = c2[L:] - c2[:-L]
    local_var = np.maximum(0.0, win_sq - (win_sum * win_sum) / L)

    raw_corr = correlate(t, r, mode="valid", method="fft")
    denom = np.sqrt(r_energy * local_var)
    out = np.zeros_like(raw_corr, dtype=np.float64)
    valid = denom > 1e-9
    out[valid] = raw_corr[valid] / denom[valid]
    return np.clip(out, -1.0, 1.0)


def _envelope_feature(x: np.ndarray, hop: int = 80) -> np.ndarray:
    """Compute onset-emphasized 100 Hz (10ms) RMS envelope resilient to slight speed stretch."""
    n = len(x) // hop
    if n < 16:
        return np.zeros(0, dtype=np.float64)
    rms = np.sqrt(np.mean(x[: n * hop].reshape(n, hop).astype(np.float64) ** 2, axis=1))
    # Smooth lightly with 3-tap kernel so 0.5-1% time stretch stays coherent inside a 3s window
    if len(rms) >= 5:
        kernel = np.array([0.25, 0.5, 0.25], dtype=np.float64)
        rms = np.convolve(rms, kernel, mode="same")
    onset = np.maximum(0.0, np.diff(rms, prepend=rms[0]))
    return onset * 1.5 + 0.45 * rms


def _evaluate_peak(
    corr: np.ndarray,
    sr_eff: float,
    min_sep_sec: float = 0.08,
    allow_negative: bool = True,
) -> tuple[float, float, float, bool]:
    """Return ``(best_pos_float, best_score, second_score, ambiguous)`` from 1D correlation curve.

    Excludes the entire descending main lobe around ``best_i`` before searching for a
    distinct secondary local maximum, preventing broad main-lobe shoulders from being
    misclassified as repetitive-beat ambiguity.
    """
    if len(corr) == 0:
        return 0.0, 0.0, 0.0, False
    abs_c = np.abs(corr) if allow_negative else np.maximum(0.0, corr)
    best_i = int(np.argmax(abs_c))
    p1 = float(abs_c[best_i])

    # Parabolic sub-sample interpolation around best_i
    best_pos = float(best_i)
    if 0 < best_i < len(abs_c) - 1:
        y0, y1, y2 = float(abs_c[best_i - 1]), float(abs_c[best_i]), float(abs_c[best_i + 1])
        denom = y0 - 2.0 * y1 + y2
        if abs(denom) > 1e-12:
            delta = 0.5 * (y0 - y2) / denom
            if -0.5 <= delta <= 0.5:
                best_pos += delta

    # Walk outward from best_i past the main lobe down to its surrounding valleys
    sep = max(2, int(round(min_sep_sec * sr_eff)))
    lo = best_i
    while lo > 0 and (best_i - lo < sep or abs_c[lo - 1] <= abs_c[lo] + 1e-6):
        if best_i - lo >= sep and abs_c[lo - 1] > abs_c[lo] + 1e-6:
            break
        lo -= 1
    hi = best_i
    last = len(abs_c) - 1
    while hi < last and (hi - best_i < sep or abs_c[hi + 1] <= abs_c[hi] + 1e-6):
        if hi - best_i >= sep and abs_c[hi + 1] > abs_c[hi] + 1e-6:
            break
        hi += 1

    # Find highest distinct secondary peak outside [lo, hi]
    mask = np.ones(len(abs_c), dtype=bool)
    mask[lo : hi + 1] = False
    p2 = float(abs_c[mask].max()) if mask.any() else 0.0

    # Repetitive-beat multi-solution ambiguity check
    ambiguous = bool(p1 >= 0.30 and (p2 >= 0.85 * p1 or (p1 - p2) < 0.07))
    return best_pos, p1, p2, ambiguous


def _measure_window_delay(
    ref: np.ndarray,
    tgt: np.ndarray,
    sr: int,
    ref_start: int,
    win_len: int,
    max_search_samples: int,
) -> dict[str, Any]:
    """Estimate local delay for one reference window using PCM + envelope fallback."""
    t_center = (ref_start + win_len * 0.5) / sr
    t_start = ref_start / sr
    t_end = (ref_start + win_len) / sr
    base_entry: dict[str, Any] = {
        "start_sec": round(t_start, 3),
        "end_sec": round(t_end, 3),
        "center_sec": round(t_center, 3),
        "offset_ms": None,
        "confidence": 0.0,
        "secondary_peak": 0.0,
        "method": "",
        "status": "inconclusive",
        "reliable": False,
        "note": "",
    }

    ref_win = ref[ref_start : ref_start + win_len]
    if len(ref_win) < max(64, win_len // 2):
        base_entry["status"] = "skipped_no_overlap"
        base_entry["note"] = "参考音轨长度不足，跳过窗口"
        return base_entry

    ref_rms = float(np.sqrt(np.mean(ref_win.astype(np.float64) ** 2)))
    if ref_rms < 1e-4:
        base_entry["status"] = "skipped_silence"
        base_entry["note"] = "参考音轨该窗口为静音，跳过"
        return base_entry

    search_lo = max(0, ref_start - max_search_samples)
    search_hi = min(len(tgt), ref_start + win_len + max_search_samples)
    if search_hi - search_lo < len(ref_win):
        base_entry["status"] = "skipped_no_overlap"
        base_entry["note"] = "目标音轨在该时间区无重叠音频，跳过"
        return base_entry

    tgt_slice = tgt[search_lo:search_hi]
    tgt_rms = float(np.sqrt(np.mean(tgt_slice.astype(np.float64) ** 2)))
    if tgt_rms < 1e-4:
        base_entry["status"] = "skipped_silence"
        base_entry["note"] = "目标音轨该窗口为静音，跳过"
        return base_entry

    # 1. Raw PCM 1D normalized sliding cross-correlation (allows polarity flip)
    corr_pcm = _sliding_norm_xcorr(ref_win, tgt_slice)
    pos_pcm, p1_pcm, p2_pcm, amb_pcm = _evaluate_peak(corr_pcm, float(sr), allow_negative=True)
    offset_pcm_sec = (ref_start - (search_lo + pos_pcm)) / float(sr)

    # 2. Envelope fallback (strictly positive correlation; handles stretch/mastering/vocal-vs-inst)
    hop = 80  # 100 Hz envelope (10ms resolution, sub-sample interpolated to ~1-2ms)
    env_sr = float(sr) / hop
    r_env = _envelope_feature(ref_win, hop=hop)
    t_env = _envelope_feature(tgt_slice, hop=hop)
    corr_env = _sliding_norm_xcorr(r_env, t_env)
    pos_env, p1_env, p2_env, amb_env = _evaluate_peak(corr_env, env_sr, allow_negative=False)
    offset_env_sec = (ref_start - (search_lo + pos_env * hop)) / float(sr)

    # Choose stronger, non-ambiguous method
    use_pcm = p1_pcm >= 0.35 and (not amb_pcm or amb_env) and p1_pcm >= p1_env * 0.8
    if use_pcm:
        off_sec, score, p2, amb, method = offset_pcm_sec, p1_pcm, p2_pcm, amb_pcm, "pcm_xcorr"
    else:
        off_sec, score, p2, amb, method = offset_env_sec, p1_env, p2_env, amb_env, "envelope_xcorr"

    base_entry["confidence"] = round(float(score), 4)
    base_entry["secondary_peak"] = round(float(p2), 4)
    base_entry["method"] = method

    if amb:
        base_entry["status"] = "skipped_ambiguous"
        base_entry["note"] = f"存在多个相近相关峰（主峰 {score:.2f} / 次峰 {p2:.2f}，可能为重复节拍），已跳过"
        return base_entry
    if score < 0.32:
        base_entry["status"] = "low_confidence"
        base_entry["note"] = f"相关度偏低（{score:.2f}），可能为不同前奏/间奏或内容差异，不计入漂移拟合"
        return base_entry

    base_entry["offset_ms"] = round(off_sec * 1000.0, 2)
    base_entry["status"] = "ok"
    base_entry["reliable"] = True
    base_entry["note"] = "局部匹配可靠"
    return base_entry


def analyze_drift_arrays(
    ref: np.ndarray,
    target: np.ndarray,
    sample_rate: int = DEFAULT_SR,
    *,
    window_count: int = 5,
    window_sec: float | None = None,
    max_offset_sec: float = 10.0,
    ref_label: str = "",
    target_label: str = "",
) -> dict[str, Any]:
    """Analyze sync drift across >= 3 dispersed windows on pre-decoded mono arrays."""
    sr = max(1000, int(sample_rate))
    ref_dur = len(ref) / float(sr)
    tgt_dur = len(target) / float(sr)
    shared_dur = min(ref_dur, tgt_dur)

    n_win = max(3, int(window_count))
    if shared_dur < 1.5:
        return {
            "reference": ref_label,
            "target": target_label,
            "sample_rate": sr,
            "reference_duration_sec": round(ref_dur, 4),
            "target_duration_sec": round(tgt_dur, 4),
            "sign_convention": "positive_ms=target_ahead_needs_adelay; negative_ms=target_delayed_needs_atrim",
            "classification": "inconclusive",
            "reliable_windows": 0,
            "total_windows": 0,
            "median_offset_ms": None,
            "drift_rate_ms_per_sec": None,
            "estimated_cumulative_drift_ms": None,
            "splice_jump_ms": None,
            "splice_between_sec": None,
            "windows": [],
            "recommendation": "音轨有效重叠时长过短（< 1.5 秒），无法可靠判断整曲同步情况。",
        }

    if window_sec is not None and window_sec > 0:
        w_sec = min(float(window_sec), shared_dur / 2.2)
    else:
        w_sec = max(0.8, min(12.0, shared_dur / (n_win + 1.5)))
    win_len = max(256, int(round(w_sec * sr)))
    max_search_sec = min(float(max_offset_sec), max(1.0, shared_dur * 0.45))
    max_search_samples = int(round(max_search_sec * sr))

    # Place dispersed windows from early -> mid -> late across shared playable span
    margin = min(0.06 * shared_dur, 2.0)
    usable_start = margin
    usable_end = max(usable_start, shared_dur - w_sec - margin)
    if usable_end <= usable_start:
        starts_sec = [0.0]
    else:
        starts_sec = [
            usable_start + (usable_end - usable_start) * (i / max(1, n_win - 1))
            for i in range(n_win)
        ]

    windows: list[dict[str, Any]] = []
    for s_sec in starts_sec:
        s_idx = max(0, min(len(ref) - win_len, int(round(s_sec * sr))))
        windows.append(_measure_window_delay(ref, target, sr, s_idx, win_len, max_search_samples))

    reliable = [w for w in windows if w["reliable"] and w["offset_ms"] is not None]
    m = len(reliable)

    classification = "inconclusive"
    median_off: float | None = None
    drift_rate: float | None = None
    cum_drift: float | None = None
    splice_jump: float | None = None
    splice_between: list[float] | None = None
    recommendation = "可靠窗口不足，无法判断同步状态；请勿盲目应用偏移或变速，建议在波形编辑器中人工核对。"

    if m >= 2:
        ts = np.array([w["center_sec"] for w in reliable], dtype=np.float64)
        offs = np.array([w["offset_ms"] for w in reliable], dtype=np.float64)
        median_off = round(float(np.median(offs)), 2)
        spread = float(offs.max() - offs.min())

        if spread <= 12.0:
            classification = "fixed_offset"
            drift_rate = 0.0
            cum_drift = round(float(offs[-1] - offs[0]), 2)
            if abs(median_off) <= 5.0:
                recommendation = (
                    f"全曲 {m}/{len(windows)} 个可靠窗口偏移一致（中位数 {median_off:+.1f} ms，波动 {spread:.1f} ms），"
                    "开头至结尾同步良好，无需额外偏移或变速。"
                )
            elif median_off > 0:
                recommendation = (
                    f"检出稳定固定偏移 {median_off:+.1f} ms（全曲波动 {spread:.1f} ms），目标音轨偏早，"
                    "可在交付或剪辑时对目标音轨应用正向延迟（补前置静音）。"
                )
            else:
                recommendation = (
                    f"检出稳定固定偏移 {median_off:+.1f} ms（全曲波动 {spread:.1f} ms），目标音轨偏晚（前奏多出静音），"
                    "可在交付或剪辑时对目标音轨裁去开头对应时长。"
                )
        elif m >= 3:
            # Linear drift fit: off(t) = a + b * t
            slope, intercept = np.polyfit(ts, offs, 1)
            pred_lin = intercept + slope * ts
            r_lin = float(np.max(np.abs(offs - pred_lin)))
            ss_res = float(np.sum((offs - pred_lin) ** 2))
            ss_tot = float(np.sum((offs - np.mean(offs)) ** 2))
            r2_lin = 1.0 - ss_res / max(ss_tot, 1e-9)

            # Best single-step local splice fit
            best_step_res = float("inf")
            best_jump = 0.0
            best_k = 1
            for k in range(1, m):
                c1 = float(np.median(offs[:k]))
                c2 = float(np.median(offs[k:]))
                res1 = float(np.max(np.abs(offs[:k] - c1)))
                res2 = float(np.max(np.abs(offs[k:] - c2)))
                res = max(res1, res2)
                if res < best_step_res:
                    best_step_res = res
                    best_jump = c2 - c1
                    best_k = k

            is_clean_step = (
                abs(best_jump) > 12.0
                and best_step_res <= max(10.0, 0.20 * abs(best_jump))
                and best_step_res < 0.65 * r_lin
            )
            is_clean_drift = (
                r2_lin >= 0.85
                and r_lin <= max(12.0, 0.22 * spread)
                and not is_clean_step
            )

            if is_clean_step:
                classification = "local_splice"
                splice_jump = round(best_jump, 2)
                splice_between = [round(float(ts[best_k - 1]), 2), round(float(ts[best_k]), 2)]
                cum_drift = round(float(offs[-1] - offs[0]), 2)
                recommendation = (
                    f"检出局部剪切/插段跳变：约 {splice_between[0]:.1f}s–{splice_between[1]:.1f}s 间偏移突变 "
                    f"{splice_jump:+.1f} ms（前后各自平稳）。不要强行全曲变速或只用单一固定偏移，请在 DAW 中分段对齐。"
                )
            elif is_clean_drift:
                classification = "gradual_drift"
                drift_rate = round(float(slope), 4)
                cum_drift = round(float(slope * shared_dur), 2)
                recommendation = (
                    f"检出整曲逐渐漂移：斜率约 {drift_rate:+.3f} ms/s，估计全曲累计偏差约 {cum_drift:+.1f} ms。"
                    "单一固定偏移在后半段会失步，请核对母带采样率/版本差异后再决定是否分段或做微速校正。"
                )
            else:
                classification = "inconclusive"
                cum_drift = round(float(offs[-1] - offs[0]), 2)
                recommendation = (
                    f"各窗口偏移波动较大（极差 {spread:.1f} ms）但既不符合稳定线性漂移也不符合单次剪切，"
                    "证据不足，不建议直接套用变速或自动对齐，请人工听检分段确认。"
                )
        else:
            # Only 2 reliable windows and they disagree by > 12 ms -> cannot tell drift vs splice
            classification = "inconclusive"
            cum_drift = round(float(offs[-1] - offs[0]), 2)
            recommendation = (
                f"仅 {m} 个窗口可靠且偏移相差 {spread:.1f} ms，不足以区分渐变漂移与局部剪切，"
                "不建议强行变速或自动对齐，请人工核对。"
            )

    return {
        "reference": ref_label,
        "target": target_label,
        "sample_rate": sr,
        "reference_duration_sec": round(ref_dur, 4),
        "target_duration_sec": round(tgt_dur, 4),
        "sign_convention": "positive_ms=target_ahead_needs_adelay; negative_ms=target_delayed_needs_atrim",
        "classification": classification,
        "reliable_windows": m,
        "total_windows": len(windows),
        "median_offset_ms": median_off,
        "drift_rate_ms_per_sec": drift_rate,
        "estimated_cumulative_drift_ms": cum_drift,
        "splice_jump_ms": splice_jump,
        "splice_between_sec": splice_between,
        "windows": windows,
        "recommendation": recommendation,
    }


def analyze_drift(
    reference: str | Path,
    target: str | Path,
    *,
    window_count: int = 5,
    window_sec: float | None = None,
    max_offset_sec: float = 10.0,
    sample_rate: int = DEFAULT_SR,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Decode ``reference`` and ``target`` read-only and diagnose full-song sync drift."""
    ref_p = Path(reference).resolve()
    tgt_p = Path(target).resolve()
    if progress:
        progress(f"正在解码参考音频：{ref_p.name}")
    ref_arr = decode_mono_float32(ref_p, sample_rate=sample_rate)
    if progress:
        progress(f"正在解码目标音频：{tgt_p.name}")
    tgt_arr = decode_mono_float32(tgt_p, sample_rate=sample_rate)
    if progress:
        progress(f"正在分析 {max(3, int(window_count))} 个分散窗口的局部延迟…")
    return analyze_drift_arrays(
        ref_arr,
        tgt_arr,
        sample_rate=sample_rate,
        window_count=window_count,
        window_sec=window_sec,
        max_offset_sec=max_offset_sec,
        ref_label=str(ref_p),
        target_label=str(tgt_p),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="歌紡ぎ · 整曲音轨漂移诊断（只读诊断，绝不改音频或自动写入 sync）"
    )
    parser.add_argument("reference", type=Path, help="参考音轨路径（如原唱）")
    parser.add_argument("target", type=Path, help="待检目标音轨路径（如伴奏/和声）")
    parser.add_argument("--windows", type=int, default=5, help="分散检测窗口数量（至少 3，默认 5）")
    parser.add_argument("--window-sec", type=float, default=None, help="可选：单个窗口秒数（默认按曲长自适应）")
    parser.add_argument("--max-offset", type=float, default=10.0, help="单窗口最大搜索偏移秒数（默认 10.0）")
    parser.add_argument("--output", type=Path, default=None, help="可选：将 JSON 诊断报告另存至新文件")
    args = parser.parse_args(argv)

    try:
        if args.output is not None and args.output.exists():
            raise FileExistsError(f"输出路径已存在，拒绝覆盖：{args.output}")
        report = analyze_drift(
            args.reference,
            args.target,
            window_count=args.windows,
            window_sec=args.window_sec,
            max_offset_sec=args.max_offset,
            progress=lambda msg: print(msg, file=sys.stderr),
        )
        payload = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as fh:
                fh.write(payload + "\n")
        print(payload)
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
