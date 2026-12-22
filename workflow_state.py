"""Unified single-song project state, event bus, and environment detection for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
from atomic_files import write_json_atomic
from typing import Any, Callable

import lyric_files
import model_kit

APP_NAME_JP = "歌紡ぎ"
APP_NAME_EN = "Utatsumugi"
APP_DISPLAY_NAME = "歌紡ぎ · Utatsumugi"
SCHEMA_VERSION = "utatsumugi.project.v1"
LEGACY_SCHEMAS = ("karaokemad.project.v1",)
PROJECT_FILENAME = "utatsumugi.project.json"
LEGACY_PROJECT_FILENAMES = ("karaokemad.project.json",)
MAX_RECENT_PROJECTS = 10

VALID_DEFAULT_STEPS: tuple[tuple[str, str], ...] = (
    ("project", "1 工程"),
    ("audio", "2 伴奏"),
    ("lyrics", "3 歌词"),
    ("timing", "4 打轴"),
    ("nicokara", "5 样式"),
    ("mad", "6 MAD"),
    ("export", "7 导出"),
)
VALID_AUDIO_BACKENDS: tuple[str, ...] = ("auto", "cuda", "directml", "cpu")
VALID_LYRICS_LANGS: tuple[str, ...] = ("auto", "ja", "ko", "zh", "en")
VALID_DELIVERY_FORMATS: tuple[str, ...] = ("mkv", "mp4")
VALID_DELIVERY_ENGINES: tuple[str, ...] = ("nico", "ass", "none")
VALID_THEME_MODES: tuple[str, ...] = ("system", "light", "dark")

DEFAULT_APP_SETTINGS: dict[str, Any] = {
    "default_project_root": "",
    "default_audio_output_dir": "",
    "default_lyrics_dir": "",
    "default_export_dir": "",
    "default_lexicon_file": "",
    "theme_mode": "system",
    "default_step": "mad",
    "audio_backend": "auto",
    "default_lyrics_lang": "auto",
    "default_delivery_format": "mkv",
    "default_delivery_engine": "nico",
    "ctc_auto_fix": True,
    "timing_neighbor_seek": False,
    "upload_url": "https://member.bilibili.com/platform/upload/video/frame",
}


def _clean_setting_path(value: Any) -> str:
    raw = str(value or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    try:
        return str(Path(raw).expanduser())
    except OSError:
        return raw


def load_app_settings() -> dict[str, Any]:
    """Load normalized global desktop settings from Utatsumugi settings.json."""
    prefs = lyric_files.load_preferences()
    raw = prefs.get("app_settings") if isinstance(prefs.get("app_settings"), dict) else {}
    out = dict(DEFAULT_APP_SETTINGS)

    for key in (
        "default_project_root",
        "default_audio_output_dir",
        "default_lyrics_dir",
        "default_export_dir",
        "default_lexicon_file",
    ):
        if key in raw:
            out[key] = _clean_setting_path(raw.get(key))

    # Sync top-level keys stored by theme.py / karaoke_studio.py / lyric_files.py
    theme = str(prefs.get("theme_mode") or raw.get("theme_mode") or out["theme_mode"]).strip().lower()
    out["theme_mode"] = theme if theme in VALID_THEME_MODES else "system"

    step = str(raw.get("default_step") or out["default_step"]).strip().lower()
    valid_step_ids = {s[0] for s in VALID_DEFAULT_STEPS}
    out["default_step"] = step if step in valid_step_ids else "mad"

    backend = str(raw.get("audio_backend") or out["audio_backend"]).strip().lower()
    out["audio_backend"] = backend if backend in VALID_AUDIO_BACKENDS else "auto"

    lang = str(raw.get("default_lyrics_lang") or out["default_lyrics_lang"]).strip().lower()
    out["default_lyrics_lang"] = lang if lang in VALID_LYRICS_LANGS else "auto"

    fmt = str(raw.get("default_delivery_format") or out["default_delivery_format"]).strip().lower()
    out["default_delivery_format"] = fmt if fmt in VALID_DELIVERY_FORMATS else "mkv"

    eng = str(raw.get("default_delivery_engine") or out["default_delivery_engine"]).strip().lower()
    out["default_delivery_engine"] = eng if eng in VALID_DELIVERY_ENGINES else "nico"

    if "ctc_auto_fix" in raw:
        out["ctc_auto_fix"] = bool(raw.get("ctc_auto_fix"))
    out["timing_neighbor_seek"] = raw.get("timing_neighbor_seek") is True

    url = str(prefs.get("upload_url") or raw.get("upload_url") or out["upload_url"]).strip()
    out["upload_url"] = url or DEFAULT_APP_SETTINGS["upload_url"]
    return out


def save_app_settings(updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist global desktop settings into settings.json (atomic write)."""
    merged = load_app_settings()
    for key, value in (updates or {}).items():
        if key not in DEFAULT_APP_SETTINGS:
            continue
        if key in (
            "default_project_root",
            "default_audio_output_dir",
            "default_lyrics_dir",
            "default_export_dir",
            "default_lexicon_file",
        ):
            merged[key] = _clean_setting_path(value)
        elif key == "theme_mode":
            v = str(value or "").strip().lower()
            merged[key] = v if v in VALID_THEME_MODES else "system"
        elif key == "default_step":
            v = str(value or "").strip().lower()
            merged[key] = v if v in {s[0] for s in VALID_DEFAULT_STEPS} else "mad"
        elif key == "audio_backend":
            v = str(value or "").strip().lower()
            merged[key] = v if v in VALID_AUDIO_BACKENDS else "auto"
        elif key == "default_lyrics_lang":
            v = str(value or "").strip().lower()
            merged[key] = v if v in VALID_LYRICS_LANGS else "auto"
        elif key == "default_delivery_format":
            v = str(value or "").strip().lower()
            merged[key] = v if v in VALID_DELIVERY_FORMATS else "mkv"
        elif key == "default_delivery_engine":
            v = str(value or "").strip().lower()
            merged[key] = v if v in VALID_DELIVERY_ENGINES else "nico"
        elif key == "ctc_auto_fix":
            merged[key] = bool(value)
        elif key == "timing_neighbor_seek":
            merged[key] = value is True
        elif key == "upload_url":
            v = str(value or "").strip()
            merged[key] = v or DEFAULT_APP_SETTINGS["upload_url"]

    top_changes: dict[str, Any] = {
        "app_settings": dict(merged),
        "theme_mode": merged["theme_mode"],
        "upload_url": merged["upload_url"],
    }
    if merged["default_lyrics_dir"]:
        top_changes["lyrics_folder"] = merged["default_lyrics_dir"]
    lyric_files.save_preferences(**top_changes)
    return merged


def reset_app_settings() -> dict[str, Any]:
    """Reset global desktop settings back to defaults without touching personal dictionary or recent projects."""
    return save_app_settings(dict(DEFAULT_APP_SETTINGS))


def default_save_dir(
    kind: str,
    ctx: "ProjectContext | None" = None,
    *,
    source_path: str | Path | None = None,
) -> Path:
    """Resolve the default directory for save/open dialogs based on Settings and active project."""
    cfg = load_app_settings()
    if kind == "project":
        if cfg["default_project_root"] and Path(cfg["default_project_root"]).is_dir():
            return Path(cfg["default_project_root"])
        if ctx is not None and ctx.project_dir and ctx.project_dir.parent.is_dir():
            return ctx.project_dir.parent
        return Path.home()

    if kind == "audio":
        if cfg["default_audio_output_dir"] and Path(cfg["default_audio_output_dir"]).is_dir():
            return Path(cfg["default_audio_output_dir"])
        if source_path:
            sp = Path(source_path)
            if sp.parent.is_dir():
                return sp.parent
        return ctx.working_dir() if ctx is not None else Path(__file__).resolve().parent

    if kind in ("lyrics", "timing"):
        if cfg["default_lyrics_dir"] and Path(cfg["default_lyrics_dir"]).is_dir():
            return Path(cfg["default_lyrics_dir"])
        if ctx is not None:
            return ctx.working_dir()
        saved = lyric_files.load_preferences().get("lyrics_folder")
        if isinstance(saved, str) and saved and Path(saved).is_dir():
            return Path(saved)
        return Path(__file__).resolve().parent

    if kind == "export":
        if ctx is not None and ctx.export_dir:
            return Path(ctx.export_dir)
        if cfg["default_export_dir"] and Path(cfg["default_export_dir"]).is_dir():
            return Path(cfg["default_export_dir"])
        base = ctx.working_dir() if ctx is not None else Path(__file__).resolve().parent
        return base / "exports"

    return ctx.working_dir() if ctx is not None else Path(__file__).resolve().parent

AUDIO_EXTS = (".flac", ".wav", ".mp3", ".m4a", ".aac", ".ogg", ".wma")
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v")
_LRC_TIMESTAMP_RE = re.compile(r"[\[<]\d{1,2}:\d{2}[.:]\d{2,3}[\]>]")


def lyrics_has_timestamps(path: str | Path) -> bool:
    """Return True if a lyrics file contains LRC/Rhythmica/SRT-like time tags."""
    try:
        p = Path(path)
        if not p.is_file():
            return False
        raw = p.read_bytes()[:65536]
        text = ""
        for enc in ("utf-8-sig", "utf-8", "cp932", "gb18030"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if not text:
            text = raw.decode("utf-8", errors="ignore")
        return bool(_LRC_TIMESTAMP_RE.search(text))
    except OSError:
        return False


def classify_audio_role(path: str | Path) -> str:
    """Classify an audio file into 'vocals_audio' | 'instrumental_audio' | 'chorus_audio' | 'source_audio'."""
    stem = Path(path).stem.lower()
    if any(k in stem for k in ("chorus", "backing", "留和声", "和声伴奏")):
        return "chorus_audio"
    if any(k in stem for k in ("off_vocal", "off vocal", "offvocal", "instrumental", "纯伴奏", "伴奏")) or re.search(
        r"(?:^|[\s_\-\[\(])inst(?:$|[\s_\-\]\)])", stem
    ):
        return "instrumental_audio"
    if any(k in stem for k in ("vocal", "人声", "主唱")):
        return "vocals_audio"
    return "source_audio"


PORTABLE_RELEASE_URL = "https://github.com/blackmilkysky-sudo/KaraokeMAD/releases"
RUNTIME_DOWNLOAD_URLS: dict[str, str] = {
    "portable_release": PORTABLE_RELEASE_URL,
    "ffmpeg": "https://www.gyan.dev/ffmpeg/builds/",
    "onnxruntime_directml": "https://onnxruntime.ai/docs/execution-providers/DirectML-ExecutionProvider.html",
}


@dataclass(frozen=True)
class ToolSpec:
    key: str
    label: str
    exe_names: tuple[str, ...]
    hint_paths: tuple[str, ...]
    stage: str
    download_url: str = ""


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        key="strange_uta_game",
        label="StrangeUtaGame (SUG)",
        exe_names=("StrangeUtaGame.exe", "SUG.exe"),
        hint_paths=(
            r"D:\StrangeUtaGame\StrangeUtaGame.exe",
            r"C:\Program Files\StrangeUtaGame\StrangeUtaGame.exe",
            r"C:\StrangeUtaGame\StrangeUtaGame.exe",
        ),
        stage="阶段 4",
        download_url="https://github.com/karaoke-studio/StrangeUtaGame/releases",
    ),
    ToolSpec(
        key="link_lyrics",
        label="Lin-K Lyrics",
        exe_names=("Lin-K Lyrics.exe", "Karaoke Studio.exe"),
        hint_paths=(
            r"D:\Lin-K Lyrics\Lin-K Lyrics.exe",
            r"C:\Program Files\Lin-K Lyrics\Lin-K Lyrics.exe",
            r"D:\Karaoke Studio\Karaoke Studio.exe",
            r"C:\Program Files\Karaoke Studio\Karaoke Studio.exe",
        ),
        stage="阶段 4",
        download_url="https://github.com/karaoke-studio/karaoke-studio/releases",
    ),
    ToolSpec(
        key="rhythmica_lyrics",
        label="RhythmicaLyrics",
        exe_names=("RhythmicaLyrics.exe",),
        hint_paths=(
            r"C:\Program Files\RhythmicaLyrics\RhythmicaLyrics.exe",
            r"C:\Program Files (x86)\RhythmicaLyrics\RhythmicaLyrics.exe",
        ),
        stage="阶段 4",
        download_url="https://www.vector.co.jp/soft/winnt/art/se492796.html",
    ),
    ToolSpec(
        key="nicokara",
        label="NicoKara Maker 3",
        exe_names=("NicoKaraMaker3.exe", "ニコカラメーカー3.exe"),
        hint_paths=(
            r"C:\Program Files\NicoKaraMaker3\NicoKaraMaker3.exe",
            r"D:\NicoKaraMaker3\NicoKaraMaker3.exe",
        ),
        stage="阶段 5",
        download_url="https://shinta.coresv.com/software/nicokaramaker3-jpn/",
    ),
    ToolSpec(
        key="after_effects",
        label="Adobe After Effects",
        exe_names=("AfterFX.exe",),
        hint_paths=(
            r"C:\Program Files\Adobe\Adobe After Effects 2026\Support Files\AfterFX.exe",
            r"C:\Program Files\Adobe\Adobe After Effects 2025\Support Files\AfterFX.exe",
            r"C:\Program Files\Adobe\Adobe After Effects 2024\Support Files\AfterFX.exe",
            r"C:\Program Files\Adobe\Adobe After Effects 2023\Support Files\AfterFX.exe",
        ),
        stage="阶段 6",
        download_url="https://www.adobe.com/products/aftereffects.html",
    ),
    ToolSpec(
        key="premiere",
        label="Adobe Premiere Pro",
        exe_names=("Adobe Premiere Pro.exe",),
        hint_paths=(
            r"C:\Program Files\Adobe\Adobe Premiere Pro 2026\Adobe Premiere Pro.exe",
            r"C:\Program Files\Adobe\Adobe Premiere Pro 2025\Adobe Premiere Pro.exe",
            r"C:\Program Files\Adobe\Adobe Premiere Pro 2024\Adobe Premiere Pro.exe",
            r"C:\Program Files\Adobe\Adobe Premiere Pro 2023\Adobe Premiere Pro.exe",
        ),
        stage="阶段 6",
        download_url="https://www.adobe.com/products/premiere.html",
    ),
    ToolSpec(
        key="davinci",
        label="DaVinci Resolve",
        exe_names=("Resolve.exe",),
        hint_paths=(
            r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe",
            r"D:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe",
        ),
        stage="阶段 6",
        download_url="https://www.blackmagicdesign.com/products/davinciresolve",
    ),
    ToolSpec(
        key="audition",
        label="Adobe Audition",
        exe_names=("Adobe Audition.exe",),
        hint_paths=(
            r"C:\Program Files\Adobe\Adobe Audition 2026\Adobe Audition.exe",
            r"C:\Program Files\Adobe\Adobe Audition 2025\Adobe Audition.exe",
            r"C:\Program Files\Adobe\Adobe Audition 2024\Adobe Audition.exe",
            r"C:\Program Files\Adobe\Adobe Audition 2023\Adobe Audition.exe",
        ),
        stage="阶段 2 / 6",
        download_url="https://www.adobe.com/products/audition.html",
    ),
)


def tool_download_url(key: str) -> str:
    """Return the verified official download page URL for an external tool key."""
    for spec in TOOL_SPECS:
        if spec.key == key:
            return spec.download_url
    return ""


def _norm_path(value: str | Path | None) -> str:
    if not value:
        return ""
    try:
        return str(Path(value).expanduser().resolve())
    except OSError:
        return str(value).strip()


def resolve_ffmpeg(*, required: bool = False) -> str:
    """Resolve bundled imageio-ffmpeg or PATH ffmpeg executable."""
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        path = get_ffmpeg_exe()
        if os.environ.get("IMAGEIO_FFMPEG_EXE") and not (path and Path(path).is_file()):
            # The bundled package trusts the override without checking it.
            # Retry its automatic search without changing the process environment.
            from imageio_ffmpeg._utils import _get_ffmpeg_exe
            path = _get_ffmpeg_exe()
        if path and Path(path).is_file():
            return str(Path(path).resolve())
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if found and Path(found).is_file():
        return str(Path(found).resolve())
    if required:
        raise RuntimeError("未找到可用的本地 FFmpeg 可执行文件。")
    return ""


_detect_ffmpeg = resolve_ffmpeg


def _lookup_app_path(exe_name: str) -> str:
    """Resolve installed Windows desktop executables via HKLM/HKCU App Paths registry."""
    if os.name != "nt" or not exe_name:
        return ""
    import winreg

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                raw, _ = winreg.QueryValueEx(key, "")
                cleaned = os.path.expandvars(str(raw or "").strip().strip('"'))
                if cleaned and Path(cleaned).is_file():
                    return str(Path(cleaned).resolve())
        except OSError:
            continue
    return ""


def _scan_adobe_family(folder_prefix: str, exe_name: str, subdir: str = "") -> str:
    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Adobe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Adobe",
        Path(r"D:\Program Files\Adobe"),
        Path(r"D:\Adobe"),
    ]
    short_prefix = folder_prefix.removeprefix("Adobe ").strip()
    prefixes = tuple(dict.fromkeys(p.lower() for p in (folder_prefix, short_prefix) if p))
    for root in roots:
        if not root.is_dir():
            continue
        try:
            candidates = sorted(
                (p for p in root.iterdir() if p.is_dir() and any(p.name.lower().startswith(pref) for pref in prefixes)),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            continue
        for cand in candidates:
            target = cand / subdir / exe_name if subdir else cand / exe_name
            if target.is_file():
                return str(target.resolve())
            # Also inspect one nested version directory (e.g. D:\Premiere Pro\Adobe Premiere Pro 2024\...)
            try:
                nested = sorted((c for c in cand.iterdir() if c.is_dir()), key=lambda p: p.name, reverse=True)
            except OSError:
                nested = []
            for sub in nested[:6]:
                target2 = sub / subdir / exe_name if subdir else sub / exe_name
                if target2.is_file():
                    return str(target2.resolve())
    return ""


NICOKARA_STORE_PREFIX = "22724shinta.nicokaramaker3_"
NICOKARA_STORE_PUBLISHER = "7y6dzca6yqjvw"
NICOKARA_STORE_AUMID = f"22724SHINTA.NicokaraMaker3_{NICOKARA_STORE_PUBLISHER}!App"


def find_store_nicokara() -> str:
    # Packaged installations need not be in PATH and the directory is versioned.
    if os.name != "nt":
        return ""
    import winreg

    key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as packages:
            for i in range(winreg.QueryInfoKey(packages)[0]):
                name = winreg.EnumKey(packages, i)
                if not (
                    name.lower().startswith(NICOKARA_STORE_PREFIX)
                    and name.endswith(f"_{NICOKARA_STORE_PUBLISHER}")
                ):
                    continue
                with winreg.OpenKey(packages, name) as entry:
                    path = Path(winreg.QueryValueEx(entry, "PackageRootFolder")[0]) / "NicoKaraMaker3.exe"
                    if path.is_file():
                        return str(path)
    except OSError:
        pass
    return ""


_store_nicokara = find_store_nicokara


def detect_tool_path(spec: ToolSpec, saved_overrides: dict[str, str] | None = None) -> str:
    overrides = saved_overrides or {}
    saved = overrides.get(spec.key, "")
    if saved and Path(saved).is_file():
        return str(Path(saved).resolve())

    for exe in spec.exe_names:
        hit = shutil.which(exe)
        if hit and Path(hit).is_file():
            return str(Path(hit).resolve())
        reg_hit = _lookup_app_path(exe)
        if reg_hit:
            return reg_hit

    for hint in spec.hint_paths:
        if Path(hint).is_file():
            return str(Path(hint).resolve())

    if spec.key == "nicokara":
        return _store_nicokara()
    if spec.key == "after_effects":
        hit = _scan_adobe_family("Adobe After Effects", "AfterFX.exe", "Support Files")
        if hit:
            return hit
    elif spec.key == "premiere":
        hit = _scan_adobe_family("Adobe Premiere Pro", "Adobe Premiere Pro.exe")
        if hit:
            return hit
    elif spec.key == "audition":
        hit = _scan_adobe_family("Adobe Audition", "Adobe Audition.exe")
        if hit:
            return hit

    return ""


def _uses_portable_python(executable: str) -> bool:
    runtime = Path(__file__).resolve().parent / "runtime"
    python = Path(executable).resolve()
    return (python.parent == runtime and python.name.lower() in {"python.exe", "pythonw.exe"}
            and python.is_file())


def detect_environment(saved_overrides: dict[str, str] | None = None) -> dict[str, Any]:
    """Inspect bundled Python, FFmpeg, ONNX runtime providers, AI models, and external NLE tools."""
    overrides = dict(saved_overrides or {})
    if saved_overrides is None:
        prefs = lyric_files.load_preferences()
        if isinstance(prefs.get("tool_paths"), dict):
            overrides = dict(prefs["tool_paths"])

    import ort_backend
    onnx_providers = ort_backend.available()

    tools: dict[str, dict[str, Any]] = {}
    for spec in TOOL_SPECS:
        detected = detect_tool_path(spec, overrides)
        tools[spec.key] = {
            "key": spec.key,
            "label": spec.label,
            "stage": spec.stage,
            "path": detected,
            "found": bool(detected and Path(detected).is_file()),
            "overridden": bool(overrides.get(spec.key) and Path(overrides[spec.key]).is_file()),
            "download_url": spec.download_url,
        }

    models = {
        "uvr_mdx": {
            "name": model_kit.MDX,
            "label": "UVR 人声/伴奏分离模型",
            "ready": model_kit.ready(model_kit.MDX),
            "path": str((model_kit.FOLDER / model_kit.MDX).resolve()),
        },
        "kana_ctc": {
            "name": model_kit.KANA,
            "label": "本地听音核对模型 (kaiwa-kana-ctc)",
            "ready": model_kit.ready(model_kit.KANA) and model_kit.ready(model_kit.VOCAB),
            "path": str((model_kit.FOLDER / model_kit.KANA).resolve()),
        },
    }
    missing = model_kit.missing_models()

    ffmpeg_path = _detect_ffmpeg()
    return {
        "python": {
            "executable": str(Path(sys.executable).resolve()),
            "version": sys.version.split()[0],
            "portable": _uses_portable_python(sys.executable),
        },
        "ffmpeg": {
            "path": ffmpeg_path,
            "found": bool(ffmpeg_path),
        },
        "onnx_providers": onnx_providers,
        "gpu_available": any(p in ("DmlExecutionProvider","CUDAExecutionProvider") for p in onnx_providers),
        "models": models,
        "missing_models": missing,
        "missing_models_mb": round(model_kit.missing_size_mb(missing), 1),
        "tools": tools,
    }


def runtime_guidance(env: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Return actionable guidance items when portable runtime, FFmpeg, ONNX, GPU, or AI models are missing."""
    data = detect_environment() if env is None else env
    items: list[dict[str, str]] = []

    py_info = data.get("python") or {}
    if not py_info.get("portable", True):
        items.append({
            "key": "portable_python",
            "severity": "warn",
            "title": "当前未使用内置 Python",
            "detail": "请用便携包内的启动脚本打开程序。若缺少 runtime 目录或解释器，请从 Releases 下载完整便携压缩包。",
            "url": PORTABLE_RELEASE_URL,
        })

    ff_info = data.get("ffmpeg") or {}
    if not ff_info.get("found", False):
        items.append({
            "key": "ffmpeg",
            "severity": "error",
            "title": "缺少 FFmpeg",
            "detail": "音视频解码、听音与 MP4 导出均依赖 FFmpeg；请下载完整便携包，或前往官方构建页下载并加入 PATH。",
            "url": RUNTIME_DOWNLOAD_URLS["ffmpeg"],
        })

    providers = data.get("onnx_providers") or []
    if not providers:
        items.append({
            "key": "onnxruntime",
            "severity": "error",
            "title": "缺少 ONNX Runtime",
            "detail": "伴奏分离、和声提取与本地听音打轴需要 ONNX Runtime；请下载完整便携压缩包。",
            "url": PORTABLE_RELEASE_URL,
        })
    elif not data.get("gpu_available", False):
        items.append({
            "key": "gpu_accel",
            "severity": "info",
            "title": "当前为 CPU 推理模式",
            "detail": "AI 功能仍可离线运行；Windows 显卡可使用内置 DirectML 加速（详见加速说明）。",
            "url": RUNTIME_DOWNLOAD_URLS["onnxruntime_directml"],
        })

    if "missing_models" in data:
        missing = list(data.get("missing_models") or [])
        mb = float(data.get("missing_models_mb", model_kit.missing_size_mb(missing)))
    else:
        models = data.get("models") or {}
        missing = []
        if models and not (models.get("uvr_mdx") or {}).get("ready", True):
            missing.append(model_kit.MDX)
        if models and not (models.get("kana_ctc") or {}).get("ready", True):
            missing.extend([model_kit.KANA, model_kit.VOCAB])
        mb = model_kit.missing_size_mb(missing)
    if missing:
        items.append({
            "key": "models",
            "severity": "warn",
            "title": f"有 {len(missing)} 个本地 AI 模型未下载（约 {mb:.0f} MB）",
            "detail": "点击「下载缺失模型」可一键拉取并校验 SHA-256（支持国内镜像自动回退与随时取消）。",
            "url": PORTABLE_RELEASE_URL,
        })

    return items


def recent_projects(*, existing_only: bool = True) -> list[str]:
    prefs = lyric_files.load_preferences()
    items = prefs.get("recent_projects", [])
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for raw in items:
        if not isinstance(raw, str) or not raw or raw in result:
            continue
        if existing_only and not raw.startswith("\\\\"):
            try:
                if not Path(raw).is_file():
                    continue
            except OSError:
                continue
        result.append(raw)
    return result[:MAX_RECENT_PROJECTS]


def remember_project(path: str | Path) -> list[str]:
    norm = _norm_path(path)
    items = [p for p in recent_projects() if p != norm]
    if norm:
        items.insert(0, norm)
    items = items[:MAX_RECENT_PROJECTS]
    try:
        lyric_files.save_preferences(recent_projects=items)
    except OSError:
        pass
    return items


class ProjectContext:
    """Shared observable state for one KaraokeMAD song workflow across steps 1-7."""

    FIELDS: tuple[str, ...] = (
        "song_title",
        "source_audio",
        "instrumental_audio",
        "vocals_audio",
        "chorus_audio",
        "lyrics_file",
        "reference_json",
        "timed_lrc",
        "nicokara_project",
        "cue_font_file",
        "mad_videos",
        "mad_work_dir",
        "mad_project_file",
        "export_dir",
        "exports",
        "audio_sync",
        "notes",
        "extras",
    )

    def __init__(self) -> None:
        self.project_dir: Path | None = None
        self.project_file: Path | None = None
        self.song_title: str = "未命名工程"

        # Stage 2: Audio stems & alignment
        self.source_audio: str = ""
        self.instrumental_audio: str = ""
        self.vocals_audio: str = ""
        self.chorus_audio: str = ""
        self.audio_sync: dict[str, Any] = {}

        # Stage 3 & 4: Lyrics & timing
        self.lyrics_file: str = ""
        self.reference_json: str = ""
        self.timed_lrc: str = ""
        # Session-only display override: never write a draft or mutate the audio/timing source.
        self._preview_script: tuple[Path, int, str] | None = None

        # Stage 5: NicoKara / subtitles
        self.nicokara_project: str = ""
        self.cue_font_file: str = ""

        # Stage 6: MAD editing
        self.mad_videos: list[str] = []
        self.mad_work_dir: str = ""
        self.mad_project_file: str = ""

        # Stage 7: Delivery & exports
        self.export_dir: str = ""
        self.exports: dict[str, str] = {}

        # Extensibility & notes
        self.notes: str = ""
        self.extras: dict[str, dict[str, Any]] = {}

        # Global tool overrides (stored in settings.json)
        prefs = lyric_files.load_preferences()
        raw_tools = prefs.get("tool_paths")
        self.tool_paths: dict[str, str] = dict(raw_tools) if isinstance(raw_tools, dict) else {}

        self._listeners: dict[str, list[Callable[[Any], None]]] = {}
        self._env_cache: dict[str, Any] | None = None

    # --- Event bus ---
    def subscribe(self, topic: str, callback: Callable[[Any], None]) -> None:
        bucket = self._listeners.setdefault(topic, [])
        if callback not in bucket:
            bucket.append(callback)

    def unsubscribe(self, topic: str, callback: Callable[[Any], None]) -> None:
        bucket = self._listeners.get(topic)
        if bucket and callback in bucket:
            bucket.remove(callback)

    def emit(self, topic: str, payload: Any = None) -> None:
        for cb in list(self._listeners.get(topic, ())):
            try:
                cb(payload)
            except Exception:
                pass
        if topic != "*":
            for cb in list(self._listeners.get("*", ())):
                try:
                    cb((topic, payload))
                except Exception:
                    pass

    # --- Environment & tools ---
    def environment(self, refresh: bool = False) -> dict[str, Any]:
        if self._env_cache is None or refresh:
            self._env_cache = detect_environment(self.tool_paths)
        return self._env_cache

    def tool_path(self, key: str) -> str:
        info = self.environment()["tools"].get(key)
        return info["path"] if info else ""

    def set_tool_path(self, key: str, path: str) -> None:
        norm = _norm_path(path) if path else ""
        if norm:
            self.tool_paths[key] = norm
        else:
            self.tool_paths.pop(key, None)
        try:
            lyric_files.save_preferences(tool_paths=dict(self.tool_paths))
        except OSError:
            pass
        self._env_cache = None
        self.emit("environment.changed", self.environment(refresh=True))

    # --- Project lifecycle ---
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "song_title": self.song_title,
            "source_audio": self.source_audio,
            "instrumental_audio": self.instrumental_audio,
            "vocals_audio": self.vocals_audio,
            "chorus_audio": self.chorus_audio,
            "audio_sync": self.audio_sync,
            "lyrics_file": self.lyrics_file,
            "reference_json": self.reference_json,
            "timed_lrc": self.timed_lrc,
            "nicokara_project": self.nicokara_project,
            "cue_font_file": self.cue_font_file,
            "mad_videos": list(self.mad_videos),
            "mad_work_dir": self.mad_work_dir,
            "mad_project_file": self.mad_project_file,
            "export_dir": self.export_dir,
            "exports": dict(self.exports),
            "notes": self.notes,
            "extras": dict(self.extras),
        }

    def _apply_dict(self, data: dict[str, Any]) -> None:
        self._preview_script = None
        self.song_title = str(data.get("song_title") or (self.project_dir.name if self.project_dir else "未命名工程"))
        for key in (
            "source_audio",
            "instrumental_audio",
            "vocals_audio",
            "chorus_audio",
            "lyrics_file",
            "reference_json",
            "timed_lrc",
            "nicokara_project",
            "cue_font_file",
            "mad_work_dir",
            "mad_project_file",
            "export_dir",
            "notes",
        ):
            val = data.get(key, "")
            setattr(self, key, str(val) if val else "")
        videos = data.get("mad_videos")
        self.mad_videos = [str(v) for v in videos if v] if isinstance(videos, list) else []
        self.exports = dict(data["exports"]) if isinstance(data.get("exports"), dict) else {}
        self.audio_sync = dict(data["audio_sync"]) if isinstance(data.get("audio_sync"), dict) else {}
        self.extras = dict(data["extras"]) if isinstance(data.get("extras"), dict) else {}

    def create_project(self, folder: str | Path, song_title: str = "") -> Path:
        directory = Path(folder).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        self.project_dir = directory
        self.project_file = directory / PROJECT_FILENAME
        self._apply_dict({"song_title": song_title.strip() or directory.name})
        self.mad_work_dir = str((directory / "mad").resolve())
        default_exp = load_app_settings().get("default_export_dir") or ""
        if default_exp and Path(default_exp).is_dir():
            self.export_dir = str((Path(default_exp) / directory.name).resolve())
        else:
            self.export_dir = str((directory / "exports").resolve())
        self._discover_folder_assets(directory)
        self.save()
        remember_project(self.project_file)
        self.emit("project.loaded", self.project_file)
        self.emit("context.changed", {"all": True})
        return self.project_file

    def open_project(self, path: str | Path) -> Path:
        target = Path(path).expanduser().resolve()
        if target.is_dir():
            manifest = next(
                (target / name for name in (PROJECT_FILENAME, *LEGACY_PROJECT_FILENAMES) if (target / name).is_file()),
                None,
            )
            if manifest is not None:
                target = manifest
            else:
                return self.create_project(target)
        if not target.is_file():
            raise FileNotFoundError(f"找不到工程文件：{target}")
        data = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("工程文件格式无效。")
        self.project_file = target
        self.project_dir = target.parent
        self._apply_dict(data)
        if not self.mad_work_dir:
            self.mad_work_dir = str((self.project_dir / "mad").resolve())
        if not self.export_dir:
            self.export_dir = str((self.project_dir / "exports").resolve())
        remember_project(self.project_file)
        self.emit("project.loaded", self.project_file)
        self.emit("context.changed", {"all": True})
        return self.project_file

    def _discover_folder_assets(self, folder: Path) -> None:
        """Auto-bind obvious files when initializing a project inside an existing song folder."""
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for item in entries:
            if not item.is_file():
                continue
            suf = item.suffix.lower()
            if suf in lyric_files.EXTENSIONS:
                resolved = str(item.resolve())
                is_timed = lyrics_has_timestamps(item)
                if is_timed and not self.timed_lrc:
                    self.timed_lrc = resolved
                if not self.lyrics_file or (is_timed and not lyrics_has_timestamps(self.lyrics_file)):
                    self.lyrics_file = resolved
            elif not self.nicokara_project and suf == ".n3proj":
                self.nicokara_project = str(item.resolve())
            elif suf in AUDIO_EXTS:
                role = classify_audio_role(item)
                if not getattr(self, role):
                    setattr(self, role, str(item.resolve()))
            elif suf in VIDEO_EXTS and str(item.resolve()) not in self.mad_videos:
                self.mad_videos.append(str(item.resolve()))

        for candidate in (
            folder / "mad" / "mad_project.json",
            folder / "mad_project.json",
            folder / "timeline.json",
        ):
            if not self.mad_project_file and candidate.is_file():
                self.mad_project_file = str(candidate.resolve())

    def save(self) -> Path | None:
        if not self.project_file:
            return None
        write_json_atomic(self.project_file, self.to_dict())
        return self.project_file

    def update(self, save_disk: bool = True, *, require_save: bool = False, **changes: Any) -> None:
        # In shortcut mode the same context is reused across songs. Keep
        # explicit replacements supplied by the caller, not the last song's outputs.
        if (not self.project_file and self.source_audio and "source_audio" in changes
                and changes["source_audio"] != self.source_audio):
            if "extras" not in changes and "delivery_dir" in self.extras:
                changes["extras"] = {k: v for k, v in self.extras.items() if k != "delivery_dir"}
            if "exports" not in changes:
                changes["exports"] = {k: v for k, v in self.exports.items()
                                      if k not in {"karaoke_on", "karaoke_off", "karaoke_chorus"}}
        previous = {k: getattr(self, k) for k in changes} if require_save else {}
        changed: dict[str, Any] = {}
        for key, value in changes.items():
            if key not in self.FIELDS:
                raise KeyError(f"Unknown ProjectContext field: {key}")
            if getattr(self, key) != value:
                setattr(self, key, value)
                changed[key] = value
        if not changed:
            return
        if save_disk and self.project_file:
            try:
                self.save()
            except Exception as exc:
                if require_save:
                    for key, value in previous.items():
                        setattr(self, key, value)
                    raise
                if not isinstance(exc, OSError):
                    raise
        if "timed_lrc" in changed or "lyrics_file" in changed:
            self._preview_script = None
        for key, value in changed.items():
            self.emit(f"field.{key}", value)
        self.emit("context.changed", changed)

    def get_extra(self, namespace: str, default: Any = None) -> Any:
        return self.extras.get(namespace, default)

    def set_extra(self, namespace: str, value: dict[str, Any], save_disk: bool = True) -> None:
        updated = dict(self.extras)
        updated[namespace] = value
        self.update(save_disk=save_disk, extras=updated)

    def bind_lyrics(
        self,
        path: str | Path,
        *,
        is_timed: bool | None = None,
        clear_stale_timed: bool = True,
        sync_lyrics_file: bool = True,
    ) -> dict[str, Any]:
        """Bind a lyrics file uploaded from ANY step so Steps 1–7 stay automatically in sync."""
        raw = str(path or "").strip()
        if not raw:
            updates: dict[str, Any] = {}
            if is_timed is True:
                updates["timed_lrc"] = ""
            else:
                updates["lyrics_file"] = ""
            self.update(**updates)
            return updates

        norm = _norm_path(raw)
        timed = lyrics_has_timestamps(norm) if is_timed is None else bool(is_timed)
        updates = {}
        if timed:
            updates["timed_lrc"] = norm
            if sync_lyrics_file or not self.lyrics_file:
                updates["lyrics_file"] = norm
        else:
            updates["lyrics_file"] = norm
            if clear_stale_timed and self.timed_lrc and _norm_path(self.timed_lrc) != norm:
                updates["timed_lrc"] = ""
        if self.song_title in ("", "未命名工程"):
            updates["song_title"] = Path(norm).stem
        self.update(**updates)
        return updates

    def bind_audio(self, path: str | Path, *, role: str = "auto") -> dict[str, Any]:
        """Bind an audio file uploaded from ANY step into the matching ProjectContext slot."""
        raw = str(path or "").strip()
        if not raw:
            if role in ("source_audio", "instrumental_audio", "vocals_audio", "chorus_audio"):
                self.update(**{role: ""})
                return {role: ""}
            return {}
        norm = _norm_path(raw)
        field = classify_audio_role(norm) if role == "auto" else role
        if field not in ("source_audio", "instrumental_audio", "vocals_audio", "chorus_audio"):
            field = "source_audio"
        updates: dict[str, Any] = {field: norm}
        if self.song_title in ("", "未命名工程") and field == "source_audio":
            updates["song_title"] = Path(norm).stem
        self.update(**updates)
        return updates

    def working_dir(self) -> Path:
        if self.project_dir and self.project_dir.is_dir():
            return self.project_dir
        for cand in (self.timed_lrc, self.lyrics_file, self.source_audio, self.chorus_audio, self.vocals_audio, self.instrumental_audio):
            if cand and Path(cand).parent.is_dir():
                return Path(cand).parent
        proj_root = load_app_settings().get("default_project_root") or ""
        if proj_root and Path(proj_root).is_dir():
            return Path(proj_root)
        return Path(__file__).resolve().parent

    def primary_audio(self) -> str:
        for cand in (self.source_audio, self.chorus_audio, self.instrumental_audio, self.vocals_audio):
            if cand and Path(cand).is_file():
                return cand
        return ""

    def set_preview_script(self, path: Path, mtime: int, mode: str | None) -> None:
        """Only Step ③'s current file may override the displayed script; '' explicitly means original."""
        if path == Path(self.active_lyrics()):
            self._preview_script = None if mode is None else (path, mtime, mode)

    def preview_script(self, path: str | Path) -> str | None:
        if self._preview_script and path:
            source, mtime, mode = self._preview_script
            try:
                if Path(path).resolve() == source and source.stat().st_mtime_ns == mtime:
                    return mode
            except OSError:
                pass
        return None

    def active_lyrics(self) -> str:
        for cand in (self.timed_lrc, self.lyrics_file):
            if cand and Path(cand).is_file():
                return cand
        return ""

    def step_readiness(self) -> dict[str, tuple[str, str]]:
        """Return (tone, badge_text) per workflow step."""
        env = self.environment()
        has_project = bool(self.project_file and self.project_file.is_file())
        has_audio = bool(self.primary_audio())
        has_stems = bool(
            (self.instrumental_audio and Path(self.instrumental_audio).is_file())
            or (self.vocals_audio and Path(self.vocals_audio).is_file())
            or (self.chorus_audio and Path(self.chorus_audio).is_file())
        )
        has_lyrics = bool(self.lyrics_file and Path(self.lyrics_file).is_file())
        has_timed = bool(self.timed_lrc and Path(self.timed_lrc).is_file())
        has_n3 = bool(self.nicokara_project and Path(self.nicokara_project).is_file())
        has_mad = bool(self.mad_project_file and Path(self.mad_project_file).is_file())
        has_exports = any(Path(p).exists() for p in self.exports.values() if p)

        return {
            "project": ("ok", "已建工程") if has_project else ("info", "快捷模式"),
            "audio": ("ok", "音轨就绪") if has_stems else (("info", "已有原曲") if has_audio else ("muted", "待导入")),
            "lyrics": ("ok", "已载歌词") if has_lyrics else ("muted", "待编辑"),
            "timing": ("ok", "已有轴") if has_timed else (("info", "可送打轴") if has_lyrics else ("muted", "待打轴")),
            "nicokara": ("ok", "已联工程") if has_n3 else (("ok", "已出 ASS") if Path(self.exports.get("karaoke_ass") or "").is_file() else ("muted", "可选")),
            "mad": ("ok", "工程就绪") if has_mad else (("info", "可剪辑") if has_audio or self.mad_videos else ("muted", "待素材")),
            "export": ("ok", f"已出 {len(self.exports)} 项") if has_exports else (("info", "待导出") if (has_mad or has_lyrics) else ("muted", "未生成")),
        }


ARCHIVE_SCHEMA = "utatsumugi.song_archive.v1"
_ARCHIVE_SCALAR_BUCKETS: tuple[tuple[str, str], ...] = (
    ("source_audio", "audio"),
    ("instrumental_audio", "audio"),
    ("vocals_audio", "audio"),
    ("chorus_audio", "audio"),
    ("lyrics_file", "lyrics"),
    ("timed_lrc", "lyrics"),
    ("reference_json", "lyrics"),
    ("nicokara_project", "nicokara"),
    ("cue_font_file", "fonts"),
    ("mad_project_file", "mad"),
)


def _archive_sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def export_project_archive(
    source: ProjectContext | str | Path,
    output_zip: str | Path,
    *,
    include_video: bool = False,
    include_exports: bool = False,
    overwrite: bool = False,
    progress: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Package a single song project and its referenced files into a portable relative-path ZIP."""
    import tempfile
    import zipfile
    from atomic_files import retry_windows_lock

    def rep(msg: str) -> None:
        if progress is not None:
            progress(msg)

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("已取消工程打包")

    check_cancel()
    if isinstance(source, ProjectContext):
        data = source.to_dict()
    else:
        p = Path(source).resolve(strict=True)
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("无效的单曲工程清单数据。")

    out_path = Path(output_zip).resolve()
    if out_path.exists() and not overwrite:
        raise FileExistsError(f"目标归档已存在，请更换文件名：{out_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    portable = json.loads(json.dumps(data, ensure_ascii=False))
    portable["schema"] = SCHEMA_VERSION
    portable["mad_work_dir"] = ""
    portable["export_dir"] = ""
    portable["mad_videos"] = []

    archived_by_src: dict[str, str] = {}
    used_arcnames: set[str] = set()
    entries: list[tuple[Path, str]] = []
    missing: list[dict[str, str]] = []

    def _register(raw_path: str, bucket: str, field_name: str) -> str:
        val = str(raw_path or "").strip()
        if not val:
            return ""
        src = Path(val)
        if not src.is_file():
            missing.append({"field": field_name, "path": val})
            return ""
        resolved = str(src.resolve())
        if resolved in archived_by_src:
            return archived_by_src[resolved]
        stem = src.stem or "asset"
        suffix = src.suffix
        cand = f"{bucket}/{stem}{suffix}"
        n = 2
        while cand.casefold() in used_arcnames:
            cand = f"{bucket}/{stem}_{n}{suffix}"
            n += 1
        used_arcnames.add(cand.casefold())
        archived_by_src[resolved] = cand
        entries.append((src.resolve(), cand))
        return cand

    for field_name, bucket in _ARCHIVE_SCALAR_BUCKETS:
        portable[field_name] = _register(portable.get(field_name, ""), bucket, field_name)

    raw_exports = portable.get("exports") if isinstance(portable.get("exports"), dict) else {}
    new_exports: dict[str, str] = {}
    if include_exports:
        for k, v in raw_exports.items():
            if isinstance(v, str) and v:
                rel = _register(v, "exports", f"exports.{k}")
                if rel:
                    new_exports[k] = rel
    portable["exports"] = new_exports

    extras = portable.get("extras") if isinstance(portable.get("extras"), dict) else {}
    kv = extras.get("karaoke_video")
    if isinstance(kv, dict) and kv.get("path"):
        if include_video:
            rel_v = _register(str(kv.get("path") or ""), "video", "extras.karaoke_video")
            if rel_v:
                extras["karaoke_video"] = {"path": rel_v, "source": new_exports.get("mad_video", "")}
            else:
                extras.pop("karaoke_video", None)
        else:
            extras.pop("karaoke_video", None)
    portable["extras"] = extras

    manifest_files: list[dict[str, Any]] = []
    fd, tmp_name = tempfile.mkstemp(prefix=".song-archive-", suffix=".zip", dir=str(out_path.parent))
    os.close(fd)
    tmp_zip = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as zf:
            for idx, (src_p, arcname) in enumerate(entries, 1):
                check_cancel()
                rep(f"正在打包 ({idx}/{len(entries)})：{src_p.name}")
                zf.write(src_p, arcname)
                manifest_files.append(
                    {
                        "archive_path": arcname,
                        "bytes": src_p.stat().st_size,
                        "sha256": _archive_sha256(src_p),
                    }
                )
            check_cancel()
            zf.writestr(PROJECT_FILENAME, json.dumps(portable, ensure_ascii=False, indent=2) + "\n")
            archive_meta = {
                "schema": ARCHIVE_SCHEMA,
                "song_title": str(portable.get("song_title") or ""),
                "file_count": len(manifest_files),
                "total_bytes": sum(f["bytes"] for f in manifest_files),
                "files": manifest_files,
                "missing": missing,
                "include_video": bool(include_video),
                "include_exports": bool(include_exports),
            }
            zf.writestr("archive_manifest.json", json.dumps(archive_meta, ensure_ascii=False, indent=2) + "\n")
        check_cancel()
        if overwrite and out_path.exists():
            retry_windows_lock(tmp_zip.replace, out_path)
        else:
            if os.name == "nt":
                retry_windows_lock(tmp_zip.rename, out_path)
            else:
                os.link(tmp_zip, out_path)
                tmp_zip.unlink(missing_ok=True)
    except BaseException:
        retry_windows_lock(tmp_zip.unlink, missing_ok=True)
        raise

    rep(f"归档打包完成：{out_path.name}")
    return {
        "ok": True,
        "archive": str(out_path),
        "song_title": str(portable.get("song_title") or ""),
        "file_count": len(manifest_files),
        "missing": missing,
    }


def _safe_zip_member(dest_root: Path, member_name: str) -> Path:
    norm = member_name.replace("\\", "/")
    if not norm or norm.startswith("/") or ":" in norm.split("/")[0]:
        raise ValueError(f"归档包含不安全路径：{member_name!r}")
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"归档包含越界路径：{member_name!r}")
    target = (dest_root / Path(*parts)).resolve()
    if dest_root != target and dest_root not in target.parents:
        raise ValueError(f"归档路径越出目标目录：{member_name!r}")
    return target


def import_project_archive(archive_zip: str | Path, dest_dir: str | Path) -> dict[str, Any]:
    """Safely extract a portable song archive ZIP and relink all relative paths to dest_dir."""
    import stat as _stat
    import zipfile
    from atomic_files import write_json_atomic

    zp = Path(archive_zip).resolve(strict=True)
    dest = Path(dest_dir).resolve()
    if (dest / PROJECT_FILENAME).exists():
        raise FileExistsError(f"目标目录已存在工程清单，不覆盖：{dest / PROJECT_FILENAME}")

    with zipfile.ZipFile(zp, "r") as zf:
        infos = zf.infolist()
        if PROJECT_FILENAME not in {i.filename.replace("\\", "/") for i in infos}:
            raise ValueError(f"归档中缺少 {PROJECT_FILENAME}，不是有效的歌紡ぎ单曲归档。")
        seen_cf: set[str] = set()
        for info in infos:
            if info.is_dir():
                continue
            mode = info.external_attr >> 16
            if _stat.S_ISLNK(mode):
                raise ValueError(f"归档包含符号链接，已拒绝解压：{info.filename!r}")
            target = _safe_zip_member(dest, info.filename)
            cf = str(target).casefold()
            if cf in seen_cf:
                raise ValueError(f"归档包含重名冲突条目：{info.filename!r}")
            seen_cf.add(cf)

        dest.mkdir(parents=True, exist_ok=True)
        restored = 0
        for info in infos:
            if info.is_dir():
                continue
            target = _safe_zip_member(dest, info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            restored += 1

    proj_file = dest / PROJECT_FILENAME
    data = json.loads(proj_file.read_text(encoding="utf-8-sig"))

    def _relink(rel: Any) -> str:
        s = str(rel or "").strip()
        if not s:
            return ""
        cand = _safe_zip_member(dest, s)
        return str(cand) if cand.is_file() else ""

    for field_name, _bucket in _ARCHIVE_SCALAR_BUCKETS:
        if data.get(field_name):
            data[field_name] = _relink(data[field_name])
    if isinstance(data.get("exports"), dict):
        data["exports"] = {k: _relink(v) for k, v in data["exports"].items() if v}
        data["exports"] = {k: v for k, v in data["exports"].items() if v}
    if isinstance(data.get("extras"), dict):
        kv = data["extras"].get("karaoke_video")
        if isinstance(kv, dict) and kv.get("path"):
            relinked_v = _relink(kv["path"])
            if relinked_v:
                data["extras"]["karaoke_video"] = {
                    "path": relinked_v,
                    "source": data.get("exports", {}).get("mad_video", ""),
                }
            else:
                data["extras"].pop("karaoke_video", None)
    data["mad_work_dir"] = str(dest / "mad")
    data["export_dir"] = str(dest / "exports")
    write_json_atomic(proj_file, data)
    return {
        "ok": True,
        "project_file": str(proj_file),
        "dest_dir": str(dest),
        "files_restored": restored,
        "song_title": str(data.get("song_title") or dest.name),
    }
