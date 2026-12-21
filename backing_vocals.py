"""Plan A: Two-stage ONNX Backing Vocals (和声/伴唱) extraction with optional De-Reverb, LRC bracket-gating, Official Off-Vocal alignment, and Audition (.sesx) export."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "audio_vendor"), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np
from scipy.io import wavfile

import audio_tools
import interchange
from atomic_files import retry_windows_lock
import model_kit
import project_ir as ir
import separate as sep

SAMPLE_RATE = sep.SAMPLE_RATE
BRACKET_RE = re.compile(r"[（(]([^（）()]{1,60})[）)]")
LRC_TAG_RE = re.compile(r"\[(\d+):(\d+)[.:](\d+)\]")


def parse_bracket_windows(
    lrc_path: str | Path,
    duration_sec: float,
    pad_sec: float = 0.35,
    default_span_sec: float = 3.2,
) -> list[dict[str, Any]]:
    """Extract time windows for bracketed backing-vocal lines/segments such as (見つけて) / （おはよう）."""
    path = Path(lrc_path).resolve(strict=True)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    parsed: list[tuple[float, float | None, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("@") or "[kana:" in line.lower():
            continue
        tags = list(LRC_TAG_RE.finditer(line))
        if not tags:
            continue
        times = [int(m.group(1)) * 60 + int(m.group(2)) + float("0." + m.group(3)) for m in tags]
        plain = LRC_TAG_RE.sub("", line).strip()
        if not plain:
            continue
        start_t = times[0]
        end_t = times[-1] if len(times) >= 2 and times[-1] > start_t + 0.1 else None
        parsed.append((start_t, end_t, plain))

    parsed.sort(key=lambda item: item[0])
    windows: list[dict[str, Any]] = []
    for idx, (start_t, end_t, plain) in enumerate(parsed):
        matches = list(BRACKET_RE.finditer(plain))
        if not matches:
            continue
        # Skip CV credit lines like 空門蒼(CV.高森奈津美)
        if all(re.match(r"^\s*(?:CV|声|声優)", m.group(1), re.I) for m in matches):
            continue
        if end_t is None:
            next_t = parsed[idx + 1][0] if idx + 1 < len(parsed) else min(duration_sec, start_t + default_span_sec)
            end_t = min(duration_sec, max(start_t + 0.6, min(next_t, start_t + default_span_sec)))
        w_start = max(0.0, start_t - pad_sec)
        w_end = min(duration_sec, end_t + pad_sec)
        label = " / ".join(m.group(0) for m in matches)
        if windows and w_start <= windows[-1]["end"] + 0.15:
            windows[-1]["end"] = max(windows[-1]["end"], w_end)
            windows[-1]["label"] = (windows[-1]["label"] + " " + label).strip()
        else:
            windows.append({"start": round(w_start, 3), "end": round(w_end, 3), "label": label})
    return windows


def apply_bracket_gate(
    audio: np.ndarray,
    sample_rate: int,
    windows: list[dict[str, Any]],
    attenuation_db: float = -12.0,
    fade_sec: float = 0.15,
) -> np.ndarray:
    """Smoothly attenuate non-bracketed regions while preserving backing vocals in bracket windows."""
    if len(audio) == 0 or not windows:
        return audio.copy()
    floor_gain = float(10.0 ** (float(attenuation_db) / 20.0))
    env = np.full(len(audio), floor_gain, dtype=np.float32)
    fade_n = max(1, int(round(max(0.01, fade_sec) * sample_rate)))

    for w in windows:
        s = max(0, min(len(audio), int(round(float(w["start"]) * sample_rate))))
        e = max(s, min(len(audio), int(round(float(w["end"]) * sample_rate))))
        if e <= s:
            continue
        env[s:e] = 1.0
        # Smooth cosine ramp in
        fi_s = max(0, s - fade_n)
        fi_len = s - fi_s
        if fi_len > 0:
            ramp = floor_gain + (1.0 - floor_gain) * 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, fi_len, dtype=np.float32)))
            env[fi_s:s] = np.maximum(env[fi_s:s], ramp)
        # Smooth cosine ramp out
        fo_e = min(len(audio), e + fade_n)
        fo_len = fo_e - e
        if fo_len > 0:
            ramp = floor_gain + (1.0 - floor_gain) * 0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, fo_len, dtype=np.float32)))
            env[e:fo_e] = np.maximum(env[e:fo_e], ramp)

    if audio.ndim == 2:
        return (audio * env[:, None]).astype(np.float32)
    return (audio * env).astype(np.float32)


def _shift_audio(arr: np.ndarray, offset_sec: float, target_len: int, sr: int) -> np.ndarray:
    out = np.zeros((target_len, 2), dtype=np.float32)
    shift = int(round(offset_sec * sr))
    if shift >= 0:
        count = min(len(arr), target_len - shift)
        if count > 0:
            out[shift : shift + count] = arr[:count]
    else:
        src_start = -shift
        count = min(len(arr) - src_start, target_len)
        if count > 0:
            out[:count] = arr[src_start : src_start + count]
    return out


def _stem_gain(*tracks):
    """Use a single gain for the four exports to preserve their mix relationship."""
    peak = max(float(np.max(np.abs(x))) for x in tracks)
    if not math.isfinite(peak):
        raise ValueError("分离音轨包含无效采样")
    return .99/peak if peak > 1 else 1.


def _write_wav_atomic(path: Path, data: np.ndarray, sr: int = SAMPLE_RATE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".wav", delete=False)
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            wavfile.write(tmp, sr, data.astype(np.float32, copy=False))
        if os.name == 'nt':
            retry_windows_lock(tmp_path.rename, path)
        else:
            os.link(tmp_path,path)
    finally:
        retry_windows_lock(tmp_path.unlink, missing_ok=True)
    return path


def extract_backing_vocals(
    source: str | Path,
    output_dir: str | Path,
    *,
    existing_vocals: str | Path | None = None,
    existing_instrumental: str | Path | None = None,
    official_inst: str | Path | None = None,
    mix_instrumental: bool = True,
    dereverb: bool = False,
    lyrics_path: str | Path | None = None,
    bracket_gate: bool = False,
    gate_attenuation_db: float = -12.0,
    backing_gain_db: float = 0.0,
    export_au_sesx: bool = True,
    progress: Callable[[int, str], None] | None = None,
    auto_download: bool = False,
    backend: str = "auto",
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run Plan A two-stage ONNX backing-vocals pipeline with all optional enhancements."""
    def report(pct: int, msg: str) -> None:
        if progress is not None:
            progress(int(pct), msg)

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("已取消和声提取")

    check_cancel()
    src_path = Path(source).resolve(strict=True)
    out_dir = Path(output_dir).resolve()

    names = ["instrumental.wav", "lead_vocals.wav", "backing_vocals.wav"]
    if mix_instrumental:
        names.append("chorus_instrumental.wav")
    if export_au_sesx:
        names.append("backing_vocals_audition.sesx")
    for name in names:
        if (out_dir/name).exists():
            raise FileExistsError(f"输出已存在，请换一个和声目录：{out_dir/name}")

    # Verify required ONNX models
    needed = [model_kit.KARA_2]
    if not existing_vocals:
        needed.insert(0, model_kit.MDX)
    if dereverb:
        needed.append(model_kit.REVERB_HQ)

    missing = [m for m in needed if not model_kit.ready(m)]
    if missing:
        if auto_download:
            model_kit.install(missing, lambda pct, msg: report(min(20, pct // 5), msg), cancelled=cancelled)
        else:
            raise ValueError(f"缺少 ONNX 模型：{', '.join(missing)}。请先点击「一键下载模型」或传入 --auto-download。")

    check_cancel()
    ff = audio_tools.FFMPEG
    report(5, "正在解码原曲音频…")
    mix = sep._decode(src_path, ff, np, cancelled=cancelled)
    check_cancel()
    duration_sec = len(mix) / SAMPLE_RATE

    # Stage 1: Obtain instrumental + full vocals
    if existing_vocals and Path(existing_vocals).is_file():
        report(20, "复用已有 vocals.wav，跳过第一段分离…")
        vocals = sep._decode(Path(existing_vocals), ff, np, cancelled=cancelled)
        if len(vocals) != len(mix):
            vocals = _shift_audio(vocals, 0.0, len(mix), SAMPLE_RATE)
        if existing_instrumental and Path(existing_instrumental).is_file() and not (official_inst and Path(official_inst).is_file()):
            report(26, "复用已有纯伴奏 (instrumental) 底轨…")
            inst = sep._decode(Path(existing_instrumental), ff, np, cancelled=cancelled)
            if len(inst) != len(mix):
                inst = _shift_audio(inst, 0.0, len(mix), SAMPLE_RATE)
        else:
            inst = mix - vocals
    else:
        report(12, "第一段分离：UVR-MDX-NET-Inst_HQ_3 提取伴奏与全部人声…")
        est, sec, primary = sep.run_mdx_array(
            mix,
            model_kit.FOLDER / model_kit.MDX, backend=backend,
            progress=lambda p, m: report(12 + int(p * 0.32), f"[1/2] {m}"),
            cancelled=cancelled,
        )
        inst, vocals = (est, sec) if primary == "Instrumental" else (sec, est)
        if existing_instrumental and Path(existing_instrumental).is_file() and not (official_inst and Path(official_inst).is_file()):
            report(45, "采用已指定的纯伴奏 (instrumental) 底轨…")
            inst = sep._decode(Path(existing_instrumental), ff, np, cancelled=cancelled)
            if len(inst) != len(mix):
                inst = _shift_audio(inst, 0.0, len(mix), SAMPLE_RATE)

    check_cancel()
    # Optional: Replace AI instrumental with aligned official lossless Off Vocal
    official_sync = None
    if official_inst and Path(official_inst).is_file():
        report(46, "正在波形对齐官方 Off Vocal 无损底轨…")
        align = audio_tools.align_audio_offset(src_path, official_inst)
        check_cancel()
        off_arr = sep._decode(Path(official_inst), ff, np, cancelled=cancelled)
        inst = _shift_audio(off_arr, align["offset_sec"], len(mix), SAMPLE_RATE)
        official_sync = align

    check_cancel()
    # Stage 2: Separate Lead Vocals vs Backing Vocals on vocals.wav using UVR_MDXNET_KARA_2.onnx
    report(50, "第二段分离：UVR_MDXNET_KARA_2 分离主唱与独立和声…")
    k_est, k_sec, k_primary = sep.run_mdx_array(
        vocals,
        model_kit.FOLDER / model_kit.KARA_2, backend=backend,
        progress=lambda p, m: report(50 + int(p * 0.30), f"[2/2] {m}"),
        cancelled=cancelled,
    )
    if k_primary == "Instrumental":
        # Karaoke 2 predicts Non-Lead (Instrumental + Backing). On pure vocals, primary == Backing Vocals.
        backing, lead = k_est, k_sec
    else:
        lead, backing = k_est, k_sec

    check_cancel()
    # Optional Bonus 1: ONNX De-Reverb on backing vocals
    if dereverb:
        report(82, "精修和声：Reverb_HQ_By_FoxJoy 去除残留主唱混响…")
        r_est, r_sec, r_primary = sep.run_mdx_array(
            backing,
            model_kit.FOLDER / model_kit.REVERB_HQ, backend=backend,
            progress=lambda p, m: report(82 + int(p * 0.10), f"[去混响] {m}"),
            cancelled=cancelled,
        )
        backing = r_sec if r_primary == "Reverb" else r_est

    check_cancel()
    # Optional Bonus 2: LRC bracket-cue gating
    bracket_windows: list[dict[str, Any]] = []
    if lyrics_path and Path(lyrics_path).is_file():
        bracket_windows = parse_bracket_windows(lyrics_path, duration_sec)
        if bracket_gate and bracket_windows:
            report(93, f"应用括号和声段平滑门控（{len(bracket_windows)} 段，非括号区 {gate_attenuation_db:+.1f} dB）…")
            backing = apply_bracket_gate(backing, SAMPLE_RATE, bracket_windows, attenuation_db=gate_attenuation_db)

    check_cancel()
    # Mix Solo Karaoke track (instrumental + backing_vocals) when enabled (default ON)
    report(95, "正在导出独立音轨与一人卡拉OK伴奏…" if mix_instrumental else "正在导出独立和声与主唱音轨…")
    b_gain = float(10.0 ** (float(backing_gain_db) / 20.0))
    chorus_inst = (inst + backing * b_gain) if mix_instrumental else None
    tracks_for_gain = (inst, lead, backing, chorus_inst) if chorus_inst is not None else (inst, lead, backing)
    level = _stem_gain(*tracks_for_gain)
    if level < 1:
        report(96, f"防止削波，输出音轨统一调整 {20*math.log10(level):.2f} dB")
        inst, lead, backing = (x * level for x in (inst, lead, backing))
        if chorus_inst is not None:
            chorus_inst = chorus_inst * level

    check_cancel()
    out_dir.mkdir(parents=True, exist_ok=True)
    inst_path = _write_wav_atomic(out_dir / "instrumental.wav", inst)
    lead_path = _write_wav_atomic(out_dir / "lead_vocals.wav", lead)
    backing_path = _write_wav_atomic(out_dir / "backing_vocals.wav", backing)
    chorus_inst_path = (
        _write_wav_atomic(out_dir / "chorus_instrumental.wav", chorus_inst)
        if chorus_inst is not None
        else None
    )

    # Optional Bonus 3: Export 3-track Audition .sesx with bracket Cue Markers
    au_path: Path | None = None
    if export_au_sesx:
        proj = ir.new_empty_project(name=f"{src_path.stem} 和声精修")
        proj["sample_rate"] = SAMPLE_RATE
        proj["duration_sec"] = round(duration_sec, 4)
        proj["tracks"]["audio"] = [
            {
                "id": "A1",
                "name": "纯伴奏 (Instrumental)",
                "role": "main",
                "path": str(inst_path),
                "original": str(inst_path),
                "offset_sec": 0.0,
                "source_in_sec": 0.0,
                "duration_sec": round(duration_sec, 4),
                "gain_db": 0.0,
                "mute": False,
                "solo": False,
                "lufs": None,
                "true_peak_dbtp": None,
                "sync_confidence": None,
            },
            {
                "id": "A2",
                "name": "独立和声 (Backing Vocals)",
                "role": "chorus",
                "path": str(backing_path),
                "original": str(backing_path),
                "offset_sec": 0.0,
                "source_in_sec": 0.0,
                "duration_sec": round(duration_sec, 4),
                "gain_db": round(float(backing_gain_db), 2),
                "mute": False,
                "solo": False,
                "lufs": None,
                "true_peak_dbtp": None,
                "sync_confidence": None,
            },
            {
                "id": "A3",
                "name": "纯主唱参考 (Lead · 默认静音)",
                "role": "lead_ref",
                "path": str(lead_path),
                "original": str(lead_path),
                "offset_sec": 0.0,
                "source_in_sec": 0.0,
                "duration_sec": round(duration_sec, 4),
                "gain_db": 0.0,
                "mute": True,
                "solo": False,
                "lufs": None,
                "true_peak_dbtp": None,
                "sync_confidence": None,
            },
        ]
        proj["markers"] = [
            {
                "id": f"m{i:03d}",
                "time": w["start"],
                "duration": round(w["end"] - w["start"], 3),
                "name": f"和声 {w['label']}",
                "kind": "cue",
                "color": "green",
            }
            for i, w in enumerate(bracket_windows, 1)
        ]
        au_path = interchange.export_audition_sesx(proj, out_dir / "backing_vocals_audition.sesx")

    report(100, "独立和声提取完成！")
    return {
        "ok": True,
        "output_dir": str(out_dir),
        "instrumental": str(inst_path),
        "lead_vocals": str(lead_path),
        "backing_vocals": str(backing_path),
        "chorus_instrumental": str(chorus_inst_path) if chorus_inst_path else "",
        "mixed_instrumental": bool(mix_instrumental),
        "audition_sesx": str(au_path) if au_path else "",
        "bracket_window_count": len(bracket_windows),
        "bracket_gate_applied": bool(bracket_gate and bracket_windows),
        "dereverb_applied": bool(dereverb),
        "stem_gain_db": round(20*math.log10(level), 4),
        "official_inst_sync": official_sync,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Utatsumugi (歌紡ぎ) 二段式 ONNX 独立和声提取 CLI")
    p.add_argument("source", type=Path, help="原唱音频路径")
    p.add_argument("output_dir", type=Path, help="输出目录")
    p.add_argument("--vocals", type=Path, default=None, help="复用已分离的 vocals.wav（跳过第一段）")
    p.add_argument("--instrumental", type=Path, default=None, help="复用已有的纯伴奏 instrumental.wav 作合成底轨")
    p.add_argument("--official-inst", type=Path, default=None, help="使用官方 Off Vocal 自动对齐作底轨")
    p.add_argument("--no-mix-instrumental", action="store_true", help="仅导出独立和声，不与 instrumental 合成 chorus_instrumental.wav")
    p.add_argument("--dereverb", action="store_true", help="使用 Reverb_HQ_By_FoxJoy.onnx 去除和声残留混响")
    p.add_argument("--lyrics", type=Path, default=None, help="时间轴 LRC（用于提取括号和声段）")
    p.add_argument("--bracket-gate", action="store_true", help="按括号歌词段对非和声区平滑衰减")
    p.add_argument("--gate-db", type=float, default=-12.0, help="非括号区衰减 dB（默认 -12）")
    p.add_argument("--backing-gain", type=float, default=0.0, help="合成一人卡拉OK伴奏时的和声增益 dB")
    p.add_argument("--no-au", action="store_true", help="不导出 Audition .sesx 三轨工程")
    p.add_argument("--auto-download", action="store_true", help="缺失模型时自动下载")
    p.add_argument("--backend", choices=("auto","cpu","directml","cuda"), default="auto")
    args = p.parse_args(argv)
    try:
        res = extract_backing_vocals(
            args.source,
            args.output_dir,
            existing_vocals=args.vocals,
            existing_instrumental=args.instrumental,
            official_inst=args.official_inst,
            mix_instrumental=not args.no_mix_instrumental,
            dereverb=args.dereverb,
            lyrics_path=args.lyrics,
            bracket_gate=args.bracket_gate,
            gate_attenuation_db=args.gate_db,
            backing_gain_db=args.backing_gain,
            export_au_sesx=not args.no_au,
            auto_download=args.auto_download,
            backend=args.backend,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
