"""Check portable model assets and restore missing files using verified downloads (with mirror fallback & cancel)."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen

from atomic_files import retry_windows_lock

FOLDER = Path(__file__).resolve().parent / 'models'
MDX = 'UVR-MDX-NET-Inst_HQ_3.onnx'
KARA_2 = 'UVR_MDXNET_KARA_2.onnx'
REVERB_HQ = 'Reverb_HQ_By_FoxJoy.onnx'
KANA = 'model.int8.onnx'
VOCAB = 'vocab.json'
TRVLVR = 'https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/'
HF = 'https://huggingface.co/shrippen/kaiwa-kana-ctc/resolve/99dd836ea672ee18abc88c7d6bb54fbbd187835b/'
HF_MIRROR = 'https://hf-mirror.com/shrippen/kaiwa-kana-ctc/resolve/99dd836ea672ee18abc88c7d6bb54fbbd187835b/'

ALL_MODELS: tuple[str, ...] = (MDX, KARA_2, REVERB_HQ, KANA, VOCAB)
MODEL_LABELS: dict[str, str] = {
    MDX: 'UVR 伴奏/人声分离模型 (Inst_HQ_3)',
    KARA_2: 'UVR 和声分离模型 (KARA_2)',
    REVERB_HQ: '和声去混响模型 (Reverb_HQ)',
    KANA: '日语听音/自动打轴模型 (kaiwa-kana-ctc)',
    VOCAB: '日语听音词表 (vocab.json)',
}
FILES = {
    MDX: (TRVLVR, 66759214, '317554b07fe1ea5279a77f2b1520a41ea4b93432560c4ffd08792c30fddf9adc'),
    KARA_2: (TRVLVR, 52786726, 'bf32e15105a09c0f7dddd2b67346146334d6f3ecb399ed7638eba2ab07cbf5f4'),
    REVERB_HQ: (TRVLVR, 66780123, '233bb5c6aaa365e568659a0a81211746fa881f8f47f82d9e864fce1f7692db80'),
    KANA: (HF, 356148324, 'a1f2bab0730eb63eaedcc24f79d23d976a64fdecf86b8cf0ccc5b10bf14126ee'),
    VOCAB: (HF, 1100, 'b7e677690af7557a65ae5dd9b922b0c5660d902463be90d443c24493fe6735b1'),
}
MIRRORS: dict[str, tuple[str, ...]] = {
    TRVLVR: (TRVLVR,),
    HF: (HF, HF_MIRROR),
}


def candidate_urls(name: str) -> list[str]:
    """Return ordered primary + fallback mirror URLs for a model file."""
    base, _size, _sha = FILES[name]
    urls: list[str] = []
    if base == HF:
        custom_hf = (os.environ.get('UTATSUMUGI_HF_MIRROR') or '').strip().rstrip('/')
        if custom_hf:
            urls.append(base.replace('https://huggingface.co', custom_hf) + name)
    for prefix in MIRRORS.get(base, (base,)):
        u = prefix + name
        if u not in urls:
            urls.append(u)
    return urls


@lru_cache(maxsize=12)
def _check(path, mtime, size, digest):
    if not digest:
        return True
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest() == digest


def ready(name: str) -> bool:
    path = FOLDER / name
    try:
        stat = path.stat()
        return stat.st_size == FILES[name][1] and _check(path, stat.st_mtime_ns, stat.st_size, FILES[name][2])
    except OSError:
        return False


def missing_models(names=None) -> list[str]:
    """Return list of requested (or all) models missing or failing integrity check."""
    targets = tuple(ALL_MODELS if names is None else names)
    return [n for n in targets if n in FILES and not ready(n)]


def missing_size_mb(names=None) -> float:
    return sum(FILES[n][1] for n in missing_models(names)) / 1048576.0


def _check_cancel(cancelled) -> None:
    if cancelled is not None and cancelled():
        raise InterruptedError('已取消模型下载')


def _download_one(url: str, name: str, size: int, sha: str, report, cancelled) -> Path:
    temp = None
    try:
        with urlopen(Request(url, headers={'User-Agent': 'Utatsumugi/1.0'}), timeout=45) as src:
            with NamedTemporaryFile(dir=FOLDER, delete=False) as dst:
                temp = Path(dst.name)
                digest = hashlib.sha256()
                while True:
                    _check_cancel(cancelled)
                    chunk = src.read(1024 * 512)
                    if not chunk:
                        break
                    if dst.tell() + len(chunk) > size:
                        raise ValueError('下载文件过大，已停止。')
                    digest.update(chunk)
                    dst.write(chunk)
                    report(
                        min(99, int(dst.tell() * 100 / size)),
                        f'正在下载 {name}  {dst.tell() / 1048576:.1f} / {size / 1048576:.1f} MB',
                    )
        _check_cancel(cancelled)
        if sha and digest.hexdigest() != sha:
            raise ValueError('下载文件校验失败，请检查网络后重试。')
        if temp.stat().st_size != size:
            raise ValueError('下载文件大小不匹配，请检查网络后重试。')
        target = FOLDER / name
        retry_windows_lock(temp.replace, target)
        temp = None
        return target
    finally:
        if temp is not None:
            retry_windows_lock(temp.unlink, missing_ok=True)


def install(names, report, *, cancelled=None):
    """Download and SHA-256 verify missing models with automatic mirror fallback and cancellation."""
    _check_cancel(cancelled)
    FOLDER.mkdir(exist_ok=True)
    for name in names:
        _check_cancel(cancelled)
        if ready(name):
            continue
        _base, size, sha = FILES[name]
        urls = candidate_urls(name)
        errors: list[str] = []
        installed = False
        for idx, url in enumerate(urls):
            _check_cancel(cancelled)
            src_hint = '（备用镜像）' if idx > 0 else ''
            report(0, f'正在连接模型下载源{src_hint}：{name}…')
            try:
                _download_one(url, name, size, sha, report, cancelled)
                installed = True
                break
            except InterruptedError:
                raise
            except Exception as exc:
                errors.append(f'{url}: {exc}')
        if not installed:
            detail = '；'.join(errors[-2:])
            raise RuntimeError(f'下载模型 {name} 失败，请检查网络连接或手动放入 models 目录。详情：{detail}')
    report(100, '模型已安装并通过校验。')
