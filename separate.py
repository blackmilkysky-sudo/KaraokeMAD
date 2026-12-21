"""Local MDX-Net inference for the karaoke stem export."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading


import model_kit
import ort_backend
DEFAULT_MODEL = model_kit.FOLDER / model_kit.MDX
SAMPLE_RATE = 44100
HOP = 1024
MODEL_HASH_BYTES = 10000 * 1024
DEFAULT_MODEL_HASH = "55657dd70583b0fedfba5f67df11d711"
VENDOR = Path(__file__).resolve().parent / "audio_vendor"


def _model_settings(model):
    # Ultimate Vocal Remover indexes its MDX settings by the model's tail hash.
    with model.open("rb") as handle:
        handle.seek(max(0, model.stat().st_size - MODEL_HASH_BYTES))
        model_hash = hashlib.md5(handle.read(), usedforsecurity=False).hexdigest()
    if model_hash == DEFAULT_MODEL_HASH:
        return 3072, 256, 6144, 1.022, "Instrumental"

    catalog = model.parent / "model_data" / "model_data.json"
    if catalog.is_file():
        entry = json.loads(catalog.read_text(encoding="utf-8-sig")).get(model_hash)
        if entry and entry.get("primary_stem") in {"Instrumental", "Vocals", "Reverb", "Other"}:
            return (
                int(entry["mdx_dim_f_set"]),
                2 ** int(entry["mdx_dim_t_set"]),
                int(entry["mdx_n_fft_scale_set"]),
                float(entry["compensate"]),
                entry["primary_stem"],
            )
    raise ValueError(f"无法识别 MDX 模型参数：{model.name}（未命中 models/model_data/model_data.json）。")


def _check_cancel(cancelled, message="已取消音频分离"):
    if cancelled is not None and cancelled():
        raise InterruptedError(message)


def run_mdx_array(mix, model, progress=None, providers=None, *, backend="auto", cancelled=None):
    """Run any cataloged UVR MDX-Net ONNX model on stereo 44.1kHz float32 mix array.

    Returns (primary_array, secondary_array, primary_stem_name).
    """
    _check_cancel(cancelled)
    model = Path(model).resolve(strict=True)
    if VENDOR.is_dir() and str(VENDOR) not in sys.path:
        sys.path.append(str(VENDOR))
    import numpy as np
    from scipy import fft

    bins, frames, fft_size, gain, primary = _model_settings(model)
    def report(pct, msg):
        if progress is not None:
            progress(int(pct), msg)

    def compute(session, device):
        def update(pct, msg):
            report(pct, f"{device} · {msg}")
        result = _infer(mix, session, bins, frames, fft_size, np, fft, update, cancelled=cancelled)
        _check_cancel(cancelled)
        result *= gain
        if not np.isfinite(result).all():
            raise ValueError("分离模型生成了无效的音频数据。")
        return result

    estimate = ort_backend.infer(model, backend, providers, report, compute)
    _check_cancel(cancelled)
    secondary = mix - estimate
    return estimate.astype(np.float32, copy=False), secondary.astype(np.float32, copy=False), primary


def _decode(source, ffmpeg, np, cancelled=None):
    _check_cancel(cancelled)
    cmd = [
        ffmpeg, "-nostdin", "-v", "error", "-i", str(source), "-map", "0:a:0",
        "-ac", "2", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if cancelled is None:
        result = subprocess.run(cmd, capture_output=True, creationflags=flags)
        returncode, stdout, stderr = result.returncode, result.stdout, result.stderr
    else:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        def _drain(pipe, sink):
            try:
                while True:
                    block = pipe.read(65536)
                    if not block:
                        break
                    sink.append(block)
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()
        try:
            while proc.poll() is None:
                if cancelled():
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=1.5)
                        except Exception:
                            pass
                    raise InterruptedError("已取消音频分离")
                try:
                    proc.wait(timeout=0.08)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
        _check_cancel(cancelled)
        returncode = proc.returncode
        stdout = b"".join(out_chunks)
        stderr = b"".join(err_chunks)
    if returncode:
        message = stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"无法读取音频。\n{message}")
    if not stdout:
        raise ValueError("所选文件没有可用的音频。")
    return np.frombuffer(stdout, dtype="<f4").reshape(-1, 2)


def _infer(mix, session, bins, frames, fft_size, np, fft, report, cancelled=None):
    input_info, = session.get_inputs()
    if input_info.shape[1:] != [4, bins, frames] or input_info.type != "tensor(float)":
        raise ValueError("ONNX 模型的输入与 MDX 参数不匹配。")

    trim = fft_size // 2
    chunk_size = HOP * (frames - 1)
    usable = chunk_size - 2 * trim
    if usable <= 0 or not 3 <= bins <= trim + 1:
        raise ValueError("MDX 模型的 FFT 参数无效。")

    # A centered, periodically sampled Hann window matches the MDX training STFT.
    window = np.hanning(fft_size + 1)[:-1].astype(np.float32)
    offsets = np.arange(frames) * HOP
    window_energy = np.zeros(chunk_size + fft_size, dtype=np.float32)
    for offset in offsets:
        window_energy[offset:offset + fft_size] += window * window
    window_energy = window_energy[2 * trim:chunk_size]

    # Trim unreliable edges, then crossfade overlapping estimates.
    overlap = usable // 4
    step = usable - overlap
    fade = np.linspace(0, 1, overlap, dtype=np.float32)
    estimate = np.zeros_like(mix)
    total = 1 + (max(0, len(mix) - usable) + step - 1) // step

    for index in range(total):
        _check_cancel(cancelled)
        start = index * step
        left = max(0, start - trim)
        right = min(len(mix), start + chunk_size - trim)
        chunk = np.zeros((2, chunk_size), dtype=np.float32)
        insert = left - start + trim
        chunk[:, insert:insert + right - left] = mix[left:right].T
        centered = np.pad(chunk, ((0, 0), (trim, trim)), mode="reflect")
        audio_frames = np.lib.stride_tricks.sliding_window_view(centered, fft_size, axis=-1)
        spectrum = fft.rfft(audio_frames[:, ::HOP] * window, axis=-1)
        spectrum = spectrum[:, :, :bins].transpose(0, 2, 1)
        features = np.stack((spectrum.real, spectrum.imag), axis=1)
        features = np.ascontiguousarray(features.reshape(1, 4, bins, frames))
        features[:, :, :3, :] = 0

        prediction, = session.run(None, {input_info.name: features})
        channels = prediction.reshape(2, 2, bins, frames)
        spectrum = (channels[:, 0] + 1j * channels[:, 1]).transpose(0, 2, 1)
        reconstructed = fft.irfft(spectrum, n=fft_size, axis=-1)
        reconstructed *= window
        waveform = np.zeros((2, chunk_size + fft_size), dtype=np.float32)
        for frame, offset in enumerate(offsets):
            waveform[:, offset:offset + fft_size] += reconstructed[:, frame]
        center = waveform[:, 2 * trim:chunk_size] / window_energy
        length = min(usable, len(mix) - start)
        if index:
            center[:, :overlap] *= fade
        if index < total - 1:
            center[:, -overlap:] *= 1 - fade
        estimate[start:start + length] += center[:, :length].T
        report(14 + 78 * (index + 1) / total, f"正在分离音频（{index + 1}/{total}）")

    return estimate


def separate(source, output_dir, progress=None, model=None, *, backend="auto", cancelled=None):
    """Return (instrumental.wav, vocals.wav) paths after local ONNX inference.

    The optional progress callback receives an integer percent and a status string.
    An alternate model needs its local UVR MDX model_data catalog.
    """
    _check_cancel(cancelled)
    source = Path(source).resolve(strict=True)
    output_dir = Path(output_dir).resolve()
    model = Path(model or DEFAULT_MODEL)
    if model.resolve()==DEFAULT_MODEL and not model_kit.ready(model_kit.MDX):
        raise ValueError('内置伴奏模型缺失或损坏，请在「伴奏与人声」中点「一键安装」。')
    if not model.is_file():
        raise FileNotFoundError(f"找不到伴奏分离模型。\n{model}")

    names = ("instrumental.wav", "vocals.wav")
    targets = tuple(output_dir / name for name in names)
    for target in targets:
        if os.path.lexists(target):
            raise FileExistsError(f"输出已存在，请选择其他文件夹。\n{target}")

    if VENDOR.is_dir() and str(VENDOR) not in sys.path:
        sys.path.append(str(VENDOR))
    try:
        import imageio_ffmpeg
        import numpy as np
        from scipy.io import wavfile
    except ImportError as error:
        raise RuntimeError(f"无法加载音频分离依赖。\n{error}") from error

    def report(percent, message):
        if progress is not None:
            progress(int(percent), message)

    report(1, "正在读取音频")
    mix = _decode(source, imageio_ffmpeg.get_ffmpeg_exe(), np, cancelled=cancelled)
    _check_cancel(cancelled)
    report(8, "正在加载分离模型")
    estimate, remainder, primary = run_mdx_array(mix, model, report, backend=backend, cancelled=cancelled)
    _check_cancel(cancelled)
    stems = (estimate, remainder) if primary == "Instrumental" else (remainder, estimate)

    report(95, "正在写入 WAV")
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".karaoke-stems-", dir=output_dir) as scratch:
        temporary = tuple(Path(scratch) / name for name in names)
        for path, stem in zip(temporary, stems):
            _check_cancel(cancelled)
            wavfile.write(path, SAMPLE_RATE, stem)
        _check_cancel(cancelled)
        published = []
        try:
            for path, target in zip(temporary, targets):
                # Renaming on Windows is atomic and fails if the destination exists.
                if os.name == "nt":
                    path.rename(target)
                else:
                    os.link(path, target)
                published.append(target)
        except OSError:
            for path in published:
                path.unlink()
            raise

    report(100, "分离完成")
    return targets


def import_instrumental(source,output_dir,progress=None,*,cancelled=None):
    """Convert an existing instrumental to stereo WAV without running separation."""
    _check_cancel(cancelled, "已取消伴奏导入")
    import imageio_ffmpeg
    import numpy as np
    from scipy.io import wavfile
    output=Path(output_dir)
    target=output/'instrumental.wav'
    if target.exists():
        raise FileExistsError('目标伴奏已存在，请换一个目录。')
    if progress:
        progress(10,'正在读取已有伴奏')
    stem=_decode(Path(source).resolve(strict=True),imageio_ffmpeg.get_ffmpeg_exe(),np,cancelled=cancelled)
    _check_cancel(cancelled, "已取消伴奏导入")
    if progress:
        progress(90,'正在写入伴奏')
    output.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='.karaoke-inst-',dir=output) as scratch:
        temp=Path(scratch)/target.name
        wavfile.write(temp,SAMPLE_RATE,stem)
        _check_cancel(cancelled, "已取消伴奏导入")
        if os.name=='nt':
            temp.rename(target)
        else:
            os.link(temp,target)
    if progress:
        progress(100,'导入完成')
    return (target,)


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='本地伴奏提取或导入')
    parser.add_argument('source',type=Path)
    parser.add_argument('output_dir',type=Path)
    parser.add_argument('--model',type=Path)
    parser.add_argument('--inst',action='store_true',help='直接导入已有伴奏')
    parser.add_argument('--backend', choices=ort_backend.LABELS, default='auto')
    args=parser.parse_args()
    def display(percent,message):
        print(f'{percent:3d}%  {message}',flush=True)
    if args.inst:
        outputs=import_instrumental(args.source,args.output_dir,display)
    else:
        outputs=separate(args.source,args.output_dir,display,args.model,backend=args.backend)
    for stem_path in outputs:
        print(stem_path)
