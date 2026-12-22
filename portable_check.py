"""Read-only portable workstation self-check for Utatsumugi (歌紡ぎ).

Inspects any target workstation directory without mutating PATH, the Windows
registry, or saved user preferences, without downloading models, and without
launching external third-party applications.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat as stat_mod
import subprocess
import sys
from typing import Any, Callable

SCHEMA = "utatsumugi.portable_check.v1"
SCHEMA_VERSION = 1

KEY_WORKSTATION_FILES: tuple[str, ...] = (
    "启动歌紡ぎ.cmd",
    "app.py",
    "studio_shell.py",
    "karaoke.py",
    "workflow_state.py",
    "workflow_steps.py",
    "atomic_files.py",
    "batch_projects.py",
    "lyrics.py",
    "lyric_files.py",
    "readings.py",
    "ass_ruby.py",
    "dual_ruby.py",
    "main_kana.py",
    "kana_variants.py",
    "korean_review_state.py",
    "hentaigana_font.py",
    "nico_style_transfer.py",
    "ui_assets/ninjal_hentaigana/ninjal_hentaigana.ttf",
    "ui_assets/ninjal_hentaigana/LICENSE.txt",
    "ui_assets/ninjal_hentaigana/UPSTREAM.md",
    "layout.py",
    "delivery.py",
    "delivery_audit.py",
    "audio_drift.py",
    "transition_qc.py",
    "portable_check.py",
    "model_kit.py",
    "ort_backend.py",
    "mad/project_ir.py",
    "mad/project_compare.py",
    "mad/director.py",
    "mad/native_preview.py",
    "mad/transition_timing.py",
    "mad/vision_backend.py",
    "qt_ui/mad_director.py",
)

KEY_WORKSTATION_DIRS: tuple[str, ...] = (
    "qt_ui",
    "mad",
)

REQUIRED_PTH_ENTRIES: tuple[str, ...] = (
    "..",
    "../vendor",
    "../audio_vendor",
    "../ui_vendor",
)

REQUIRED_VENDOR_PACKAGES: tuple[tuple[str, str], ...] = (
    ("vendor", "janome"),
    ("vendor", "pykakasi"),
    ("vendor", "jaconv"),
    ("vendor", "fontTools"),
    ("audio_vendor", "PIL"),
    ("audio_vendor", "numpy"),
    ("audio_vendor", "scipy"),
    ("audio_vendor", "imageio_ffmpeg"),
)

# Standard Japanese karaoke fonts checked read-only by filename in system Fonts
# or bundled font directories. No raw host paths are exposed in reports.
COMMON_JP_FONTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Meiryo", ("meiryo.ttc", "meiryob.ttc")),
    ("Yu Gothic", ("YuGothR.ttc", "YuGothM.ttc", "YuGothB.ttc", "yugothic.ttf")),
    ("Yu Mincho", ("yumin.ttf", "yumindb.ttf", "yuminl.ttf")),
    ("MS Gothic", ("msgothic.ttc",)),
    ("UD Digi Kyokasho", ("UDDigiKyokashoN-R.ttc", "UDDigiKyokashoN-B.ttc")),
)

# Model catalogs mirrored from model_kit.py and mad/vision_models.py so
# portable_check stays pure read-only and never triggers downloads.
_AUDIO_MODEL_META: dict[str, dict[str, Any]] = {
    "UVR-MDX-NET-Inst_HQ_3.onnx": {
        "group": "audio",
        "label": "UVR 主干人声/伴奏分离模型",
        "capability": "vocal_separation",
        "size": 66759214,
        "sha256": "317554b07fe1ea5279a77f2b1520a41ea4b93432560c4ffd08792c30fddf9adc",
    },
    "UVR_MDXNET_KARA_2.onnx": {
        "group": "audio",
        "label": "UVR 和声/主唱分离模型",
        "capability": "chorus_and_dereverb",
        "size": 52786726,
        "sha256": "bf32e15105a09c0f7dddd2b67346146334d6f3ecb399ed7638eba2ab07cbf5f4",
    },
    "Reverb_HQ_By_FoxJoy.onnx": {
        "group": "audio",
        "label": "人声去混响模型 (Reverb HQ)",
        "capability": "chorus_and_dereverb",
        "size": 66780123,
        "sha256": "233bb5c6aaa365e568659a0a81211746fa881f8f47f82d9e864fce1f7692db80",
    },
    "model.int8.onnx": {
        "group": "audio",
        "label": "本地听音核对模型 (kaiwa-kana-ctc)",
        "capability": "listening_proof_ctc",
        "size": 356148324,
        "sha256": "a1f2bab0730eb63eaedcc24f79d23d976a64fdecf86b8cf0ccc5b10bf14126ee",
    },
    "vocab.json": {
        "group": "audio",
        "label": "听音核对词表 (vocab.json)",
        "capability": "listening_proof_ctc",
        "size": 1100,
        "sha256": "b7e677690af7557a65ae5dd9b922b0c5660d902463be90d443c24493fe6735b1",
    },
}

_MAD_MODEL_META: dict[str, dict[str, Any]] = {
    "text_detect.onnx": {
        "group": "mad",
        "label": "MAD 画面字幕检测模型",
        "capability": "mad_vision_analysis",
        "size": 4745517,
        "sha256": "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
    },
    "face.onnx": {
        "group": "mad",
        "label": "MAD 动漫人脸检测模型",
        "capability": "mad_vision_analysis",
        "size": 12102558,
        "sha256": "fd860b650a4377046842c3cd80d01b0b408bdfbdb4acee5759630f82c6ef04a9",
    },
    "vision.onnx": {
        "group": "mad",
        "label": "MAD CLIP 视觉编码模型",
        "capability": "mad_vision_analysis",
        "size": 89117001,
        "sha256": "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299",
    },
    "text.onnx": {
        "group": "mad",
        "label": "MAD CLIP 文本编码模型",
        "capability": "mad_vision_analysis",
        "size": 64504507,
        "sha256": "73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a",
    },
    "tokenizer.json": {
        "group": "mad",
        "label": "MAD CLIP 分词器",
        "capability": "mad_vision_analysis",
        "size": 2224119,
        "sha256": "f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd",
    },
}

_EXTERNAL_TOOL_FALLBACK_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "strange_uta_game",
        "label": "StrangeUtaGame",
        "stage": "节奏初稿",
        "exe_names": ("StrangeUtaGame.exe",),
        "hint_paths": (),
    },
    {
        "key": "link_lyrics",
        "label": "LinkLyrics",
        "stage": "时间轴辅助",
        "exe_names": ("LinkLyrics.exe",),
        "hint_paths": (),
    },
    {
        "key": "rhythmica_lyrics",
        "label": "RhythmicaLyrics",
        "stage": "逐字打轴",
        "exe_names": ("RhythmicaLyrics.exe", "RhythmicaLyrics64.exe"),
        "hint_paths": (),
    },
    {
        "key": "nicokara",
        "label": "NicoKara Maker 3",
        "stage": "字幕 / 卡拉OK 精修",
        "exe_names": ("NicoKaraMaker3.exe",),
        "hint_paths": (),
    },
    {
        "key": "after_effects",
        "label": "Adobe After Effects",
        "stage": "后期合成",
        "exe_names": ("AfterFX.exe",),
        "hint_paths": (),
    },
    {
        "key": "premiere",
        "label": "Adobe Premiere Pro",
        "stage": "剪辑精修",
        "exe_names": ("Adobe Premiere Pro.exe",),
        "hint_paths": (),
    },
    {
        "key": "davinci",
        "label": "DaVinci Resolve",
        "stage": "调色 / 剪辑",
        "exe_names": ("Resolve.exe",),
        "hint_paths": (r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Resolve.exe",),
    },
    {
        "key": "audition",
        "label": "Adobe Audition",
        "stage": "音频母带",
        "exe_names": ("Adobe Audition.exe",),
        "hint_paths": (),
    },
)

_WINDOWS_DRIVE_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|]+\\[^\s\"'<>|]+")
_USER_HOME_POSIX_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")

_STRIPPED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONNOUSERSITE",
        "PYTHONUTF8",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "QT_PLUGIN_PATH",
        "QT_QPA_PLATFORM_PLUGIN_PATH",
        "QT_QPA_PLATFORM",
        "IMAGEIO_FFMPEG_EXE",
    }
)

_PYTHON_PROBE_SCRIPT = (
    "import importlib, json, os, sys\n"
    "root_rp = os.path.normcase(os.path.realpath(os.getcwd()))\n"
    "def _in_root(p):\n"
    "    if not p:\n"
    "        return False\n"
    "    try:\n"
    "        rp = os.path.normcase(os.path.realpath(str(p)))\n"
    "        return os.path.commonpath([root_rp, rp]) == root_rp\n"
    "    except Exception:\n"
    "        return False\n"
    "def _mod_in_root(m):\n"
    "    f = getattr(m, '__file__', None)\n"
    "    if f:\n"
    "        return _in_root(f)\n"
    "    paths = list(getattr(m, '__path__', ()) or ())\n"
    "    return bool(paths) and all(_in_root(p) for p in paths)\n"
    "res = {\n"
    "    'version': sys.version.split()[0],\n"
    "    'runtime_in_root': _in_root(sys.executable) and _in_root(sys.prefix),\n"
    "    'modules': {},\n"
    "    'external_imports': [],\n"
    "    'onnx_providers': None,\n"
    "    'onnx_error': '',\n"
    "}\n"
    "for mod in ('PySide6', 'PIL', 'numpy', 'scipy', 'janome', 'pykakasi', 'jaconv', 'fontTools', 'imageio_ffmpeg'):\n"
    "    try:\n"
    "        m = importlib.import_module(mod)\n"
    "        if _mod_in_root(m):\n"
    "            res['modules'][mod] = True\n"
    "        else:\n"
    "            res['modules'][mod] = False\n"
    "            res['external_imports'].append(mod)\n"
    "    except Exception:\n"
    "        res['modules'][mod] = False\n"
    "try:\n"
    "    import ort_backend\n"
    "    if not _mod_in_root(ort_backend):\n"
    "        res['external_imports'].append('ort_backend')\n"
    "        res['onnx_providers'] = []\n"
    "        res['onnx_error'] = 'external_import_blocked'\n"
    "    else:\n"
    "        try:\n"
    "            ort_mod = ort_backend.runtime()\n"
    "        except (OSError, ImportError) as exc:\n"
    "            res['onnx_providers'] = []\n"
    "            res['onnx_error'] = type(exc).__name__\n"
    "        else:\n"
    "            if not _mod_in_root(ort_mod):\n"
    "                res['external_imports'].append('onnxruntime')\n"
    "                res['onnx_providers'] = []\n"
    "                res['onnx_error'] = 'external_import_blocked'\n"
    "            else:\n"
    "                res['onnx_providers'] = list(ort_mod.get_available_providers())\n"
    "except Exception as exc:\n"
    "    res['onnx_providers'] = None\n"
    "    res['onnx_error'] = type(exc).__name__\n"
    "print(json.dumps(res, ensure_ascii=False))\n"
)


def _model_catalog() -> list[dict[str, Any]]:
    """Build model specification list, preferring live metadata from model_kit & mad.vision_models."""
    audio_files: dict[str, tuple[str, int, str]] = {}
    mad_files: dict[str, tuple[str, int, str]] = {}
    try:
        import model_kit  # type: ignore

        if isinstance(getattr(model_kit, "FILES", None), dict):
            audio_files = dict(model_kit.FILES)
    except Exception:
        audio_files = {}
    try:
        from mad import vision_models  # type: ignore

        if isinstance(getattr(vision_models, "FILES", None), dict):
            mad_files = dict(vision_models.FILES)
    except Exception:
        mad_files = {}

    specs: list[dict[str, Any]] = []
    for name, fallback in _AUDIO_MODEL_META.items():
        live = audio_files.get(name)
        size = int(live[1]) if live and len(live) >= 3 else int(fallback["size"])
        sha = str(live[2]) if live and len(live) >= 3 else str(fallback["sha256"])
        specs.append(
            {
                "id": f"model_audio_{_slug(name)}",
                "name": name,
                "rel_path": f"models/{name}",
                "group": "audio",
                "label": fallback["label"],
                "capability": fallback["capability"],
                "expected_size": size,
                "expected_sha256": sha,
            }
        )
    for name, live in audio_files.items():
        if name not in _AUDIO_MODEL_META and len(live) >= 3:
            specs.append(
                {
                    "id": f"model_audio_{_slug(name)}",
                    "name": name,
                    "rel_path": f"models/{name}",
                    "group": "audio",
                    "label": f"音频模型 ({name})",
                    "capability": "vocal_separation",
                    "expected_size": int(live[1]),
                    "expected_sha256": str(live[2]),
                }
            )

    for name, fallback in _MAD_MODEL_META.items():
        live = mad_files.get(name)
        size = int(live[1]) if live and len(live) >= 3 else int(fallback["size"])
        sha = str(live[2]) if live and len(live) >= 3 else str(fallback["sha256"])
        specs.append(
            {
                "id": f"model_mad_{_slug(name)}",
                "name": name,
                "rel_path": f"models/mad/{name}",
                "group": "mad",
                "label": fallback["label"],
                "capability": fallback["capability"],
                "expected_size": size,
                "expected_sha256": sha,
            }
        )
    for name, live in mad_files.items():
        if name not in _MAD_MODEL_META and len(live) >= 3:
            specs.append(
                {
                    "id": f"model_mad_{_slug(name)}",
                    "name": name,
                    "rel_path": f"models/mad/{name}",
                    "group": "mad",
                    "label": f"MAD 模型 ({name})",
                    "capability": "mad_vision_analysis",
                    "expected_size": int(live[1]),
                    "expected_sha256": str(live[2]),
                }
            )
    return specs


def _external_tool_specs() -> list[dict[str, Any]]:
    try:
        import workflow_state  # type: ignore

        raw_specs = getattr(workflow_state, "TOOL_SPECS", None)
        if raw_specs:
            out = []
            for spec in raw_specs:
                out.append(
                    {
                        "key": str(spec.key),
                        "label": str(spec.label),
                        "stage": str(spec.stage),
                        "exe_names": tuple(spec.exe_names),
                        "hint_paths": tuple(spec.hint_paths),
                    }
                )
            return out
    except Exception:
        pass
    return [dict(item) for item in _EXTERNAL_TOOL_FALLBACK_SPECS]


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _sanitize_text(text: str, root: Path | None = None) -> str:
    """Strip host-specific absolute paths so reports never leak unrelated paths."""
    if not text:
        return ""
    out = str(text)
    if root is not None:
        root_str = str(root)
        out = out.replace(root_str, "<workstation>")
        out = out.replace(root_str.replace("\\", "/"), "<workstation>")
    for env_key in ("USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        val = os.environ.get(env_key)
        if val and len(val) > 3:
            out = out.replace(val, f"<{env_key.lower()}>")
            out = out.replace(val.replace("\\", "/"), f"<{env_key.lower()}>")
    out = _UNC_PATH_RE.sub("<redacted_unc>", out)
    out = _WINDOWS_DRIVE_RE.sub("<redacted_path>", out)
    out = _USER_HOME_POSIX_RE.sub("<redacted_home>", out)
    return out


def _probe_path(path: Path) -> tuple[str, os.stat_result | None, str]:
    """Return ('file'|'dir'|'other'|'missing'|'inaccessible', stat_or_None, reason)."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "missing", None, "not_found"
    except NotADirectoryError:
        return "missing", None, "not_a_directory"
    except PermissionError:
        return "inaccessible", None, "permission_denied"
    except OSError as exc:
        return "inaccessible", None, f"os_error:{type(exc).__name__}"

    mode = st.st_mode
    if stat_mod.S_ISDIR(mode):
        return "dir", st, ""
    if stat_mod.S_ISREG(mode):
        return "file", st, ""
    return "other", st, ""


def _safe_scandir_names(path: Path) -> tuple[str, list[str], str]:
    """Return ('ok'|'missing'|'inaccessible', sorted_names, reason)."""
    try:
        with os.scandir(path) as it:
            names = sorted(entry.name for entry in it)
        return "ok", names, ""
    except FileNotFoundError:
        return "missing", [], "not_found"
    except NotADirectoryError:
        return "missing", [], "not_a_directory"
    except PermissionError:
        return "inaccessible", [], "permission_denied"
    except OSError as exc:
        return "inaccessible", [], f"os_error:{type(exc).__name__}"


def _sha256_file(path: Path) -> tuple[str | None, str]:
    """Stream SHA-256 of a file without loading it all into memory."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest(), ""
    except FileNotFoundError:
        return None, "not_found"
    except PermissionError:
        return None, "permission_denied"
    except OSError as exc:
        return None, f"os_error:{type(exc).__name__}"


def _find_bundled_ffmpeg(root: Path) -> tuple[str, Path | None, str]:
    """Locate bundled FFmpeg inside target root without searching global host PATH."""
    candidates_dirs = (
        root / "audio_vendor" / "imageio_ffmpeg" / "binaries",
        root / "audio_vendor" / "bin",
        root / "vendor" / "bin",
        root / "runtime",
        root,
    )
    inaccessible_seen = False
    for folder in candidates_dirs:
        state, names, reason = _safe_scandir_names(folder)
        if state == "inaccessible":
            inaccessible_seen = True
            continue
        if state != "ok":
            continue
        for name in names:
            low = name.lower()
            if low == "ffmpeg.exe" or (low.startswith("ffmpeg") and low.endswith(".exe")):
                cand = folder / name
                kind, st, p_reason = _probe_path(cand)
                if kind == "file":
                    return "found", cand, ""
                if kind == "inaccessible":
                    inaccessible_seen = True
    if inaccessible_seen:
        return "inaccessible", None, "permission_denied"
    return "missing", None, "not_found"


def _is_within_root(path: Path, root_real: str) -> bool:
    """Return True iff ``path`` resolves inside ``root_real`` (blocks symlinks/junctions escaping root)."""
    try:
        target_real = os.path.normcase(os.path.realpath(str(path)))
        return os.path.commonpath([root_real, target_real]) == root_real
    except (OSError, ValueError):
        return False


def _isolated_probe_env() -> dict[str, str]:
    """Return a clean child-process environment isolated from host Python/Qt/PATH masking."""
    strip = set(_STRIPPED_ENV_KEYS)
    if os.name == "nt":
        strip.add("PATH")
    env = {k: v for k, v in os.environ.items() if k.upper() not in strip}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    if os.name == "nt":
        windir = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows")
        env["PATH"] = f"{windir / 'System32'};{windir}"
    return env


def _default_python_probe(py_exe: Path, root: Path, timeout: float = 20.0) -> dict[str, Any]:
    """Run a clean read-only probe inside target workstation's portable Python."""
    env = _isolated_probe_env()
    try:
        proc = subprocess.run(
            [str(py_exe), "-B", "-X", "utf8", "-c", _PYTHON_PROBE_SCRIPT],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except PermissionError:
        return {"ok": False, "state": "unknown", "reason": "permission_denied"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "state": "unknown", "reason": "timeout"}
    except OSError as exc:
        return {"ok": False, "state": "unknown", "reason": f"exec_error:{type(exc).__name__}"}

    if proc.returncode != 0:
        return {
            "ok": False,
            "state": "unknown",
            "reason": f"exit_code_{proc.returncode}",
            "stderr_hint": _sanitize_text((proc.stderr or "").strip()[:240], root),
        }
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return {"ok": False, "state": "unknown", "reason": "empty_probe_output"}
    try:
        data = json.loads(lines[-1])
        if not isinstance(data, dict):
            return {"ok": False, "state": "unknown", "reason": "invalid_probe_json"}
        return {"ok": True, "state": "ok", "data": data}
    except json.JSONDecodeError:
        return {"ok": False, "state": "unknown", "reason": "invalid_probe_json"}


def _default_ffmpeg_probe(ffmpeg_exe: Path, root: Path, timeout: float = 15.0) -> dict[str, Any]:
    """Probe FFmpeg binary and check libass filter availability without encoding video."""
    env = _isolated_probe_env()
    try:
        ver_proc = subprocess.run(
            [str(ffmpeg_exe), "-hide_banner", "-version"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        flt_proc = subprocess.run(
            [str(ffmpeg_exe), "-hide_banner", "-filters"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except PermissionError:
        return {"ok": False, "state": "unknown", "reason": "permission_denied"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "state": "unknown", "reason": "timeout"}
    except OSError as exc:
        return {"ok": False, "state": "unknown", "reason": f"exec_error:{type(exc).__name__}"}

    if ver_proc.returncode != 0 or flt_proc.returncode != 0:
        return {
            "ok": False,
            "state": "unknown",
            "reason": f"exit_code_{ver_proc.returncode or flt_proc.returncode}",
        }

    first_line = (ver_proc.stdout or "").splitlines()[0] if ver_proc.stdout else ""
    version_match = re.search(r"ffmpeg\s+version\s+([^\s]+)", first_line, re.IGNORECASE)
    version = version_match.group(1) if version_match else "unknown"

    flt_text = flt_proc.stdout or ""
    has_ass = bool(re.search(r"^\s*[T\.S\.C]+\s+ass\s+", flt_text, re.MULTILINE))
    has_subtitles = bool(re.search(r"^\s*[T\.S\.C]+\s+subtitles\s+", flt_text, re.MULTILINE))
    return {
        "ok": True,
        "state": "ok",
        "version": version,
        "libass_ass": has_ass,
        "libass_subtitles": has_subtitles,
    }


def _default_fonts_probe(root: Path) -> dict[str, Any]:
    """Check Japanese karaoke font availability read-only without exposing raw host paths."""
    found_families: list[str] = []
    sources: dict[str, str] = {}
    inaccessible = False

    bundled_dirs = [root / "fonts", root / "ui_assets"]
    bundled_files: set[str] = set()
    for bdir in bundled_dirs:
        state, names, _ = _safe_scandir_names(bdir)
        if state == "inaccessible":
            inaccessible = True
        elif state == "ok":
            for n in names:
                if n.lower().endswith((".ttf", ".otf", ".ttc")):
                    bundled_files.add(n.lower())

    system_files: set[str] = set()
    system_font_dir_checked = False
    if os.name == "nt":
        win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        state, names, _ = _safe_scandir_names(win_fonts)
        if state == "ok":
            system_font_dir_checked = True
            system_files.update(n.lower() for n in names)
        elif state == "inaccessible":
            inaccessible = True

    for family, filenames in COMMON_JP_FONTS:
        low_names = [fn.lower() for fn in filenames]
        if any(fn in bundled_files for fn in low_names):
            found_families.append(family)
            sources[family] = "bundled"
        elif any(fn in system_files for fn in low_names):
            found_families.append(family)
            sources[family] = "system_fonts"

    return {
        "available_families": found_families,
        "missing_families": [fam for fam, _ in COMMON_JP_FONTS if fam not in found_families],
        "sources": sources,
        "bundled_font_count": len(bundled_files),
        "system_fonts_checked": system_font_dir_checked,
        "inaccessible": inaccessible,
    }


def _scan_adobe_readonly(prefix: str, exe_name: str, subdir: str = "") -> str:
    """Read-only check for standard Adobe install folders; returns source tag or ''."""
    if os.name != "nt":
        return ""
    base = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Adobe"
    state, names, _ = _safe_scandir_names(base)
    if state != "ok":
        return ""
    matching = sorted((n for n in names if n.startswith(prefix)), reverse=True)
    for name in matching:
        target = base / name / subdir / exe_name if subdir else base / name / exe_name
        kind, _, _ = _probe_path(target)
        if kind == "file":
            return "standard_install"
    return ""


def _scan_store_nicokara_readonly() -> tuple[str, str]:
    """Read-only HKCU check for MSIX NicoKara Maker 3. Never writes registry or returns raw path."""
    if os.name != "nt":
        return "", ""
    try:
        import winreg
    except ImportError:
        return "", ""
    key_path = (
        r"Software\Classes\Local Settings\Software\Microsoft\Windows"
        r"\CurrentVersion\AppModel\Repository\Packages"
    )
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as packages:
            subkey_count = winreg.QueryInfoKey(packages)[0]
            for idx in range(subkey_count):
                name = winreg.EnumKey(packages, idx)
                low = name.lower()
                if not (
                    low.startswith("22724shinta.nicokaramaker3_")
                    and low.endswith("_7y6dzca6yqjvw")
                ):
                    continue
                with winreg.OpenKey(packages, name) as entry:
                    root_folder = winreg.QueryValueEx(entry, "PackageRootFolder")[0]
                    cand = Path(str(root_folder)) / "NicoKaraMaker3.exe"
                    kind, _, _ = _probe_path(cand)
                    if kind == "file":
                        return "windows_store", ""
                    if kind == "inaccessible":
                        return "unknown", "permission_denied"
    except PermissionError:
        return "unknown", "permission_denied"
    except OSError:
        return "", ""
    return "", ""


def _default_external_tool_probe(spec: dict[str, Any]) -> dict[str, Any]:
    """Detect whether an optional external tool exists without launching it or leaking host paths."""
    key = spec["key"]
    try:
        for exe in spec.get("exe_names", ()):
            hit = shutil.which(exe)
            if hit:
                kind, _, _ = _probe_path(Path(hit))
                if kind == "file":
                    return {"status": "ok", "source": "path_env", "reason": ""}

        for hint in spec.get("hint_paths", ()):
            kind, _, reason = _probe_path(Path(hint))
            if kind == "file":
                return {"status": "ok", "source": "standard_install", "reason": ""}
            if kind == "inaccessible":
                return {"status": "unknown", "source": "none", "reason": reason}

        if key == "nicokara":
            src, reason = _scan_store_nicokara_readonly()
            if src == "windows_store":
                return {"status": "ok", "source": "windows_store", "reason": ""}
            if src == "unknown":
                return {"status": "unknown", "source": "none", "reason": reason}
        elif key == "after_effects":
            if _scan_adobe_readonly("Adobe After Effects", "AfterFX.exe", "Support Files"):
                return {"status": "ok", "source": "standard_install", "reason": ""}
        elif key == "premiere":
            if _scan_adobe_readonly("Adobe Premiere Pro", "Adobe Premiere Pro.exe"):
                return {"status": "ok", "source": "standard_install", "reason": ""}
        elif key == "audition":
            if _scan_adobe_readonly("Adobe Audition", "Adobe Audition.exe"):
                return {"status": "ok", "source": "standard_install", "reason": ""}
    except PermissionError:
        return {"status": "unknown", "source": "none", "reason": "permission_denied"}
    except OSError as exc:
        return {"status": "unknown", "source": "none", "reason": f"os_error:{type(exc).__name__}"}

    return {"status": "missing", "source": "none", "reason": "not_installed"}


def _make_item(
    *,
    item_id: str,
    section: str,
    label: str,
    status: str,
    rel_path: str | None = None,
    details: dict[str, Any] | None = None,
    impact: str = "",
    suggestion: str = "",
) -> dict[str, Any]:
    return {
        "id": item_id,
        "section": section,
        "label": label,
        "status": status,
        "rel_path": rel_path,
        "details": details or {},
        "impact": impact,
        "suggestion": suggestion,
    }


def _check_pth_file(root: Path) -> dict[str, Any]:
    """Validate runtime/python*._pth for portable relative paths (relocation safety)."""
    runtime_dir = root / "runtime"
    state, names, reason = _safe_scandir_names(runtime_dir)
    if state == "inaccessible":
        return {"status": "unknown", "reason": reason, "rel_path": "runtime", "entries": []}
    if state != "ok":
        return {"status": "missing", "reason": reason, "rel_path": "runtime", "entries": []}

    pth_names = [n for n in names if n.lower().endswith("._pth")]
    if not pth_names:
        return {"status": "missing", "reason": "no_pth_file", "rel_path": "runtime", "entries": []}

    pth_name = pth_names[0]
    pth_path = runtime_dir / pth_name
    root_real = os.path.normcase(os.path.realpath(str(root)))
    if not _is_within_root(pth_path, root_real):
        return {
            "status": "incompatible",
            "reason": "redirected_outside_root",
            "rel_path": f"runtime/{pth_name}",
            "redirected": True,
            "missing_entries": [],
            "has_absolute_paths": False,
            "absolute_path_count": 0,
            "has_parent_escape": False,
            "enables_site_packages": False,
            "entry_count": 0,
        }
    try:
        lines = [
            line.strip()
            for line in pth_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    except PermissionError:
        return {
            "status": "unknown",
            "reason": "permission_denied",
            "rel_path": f"runtime/{pth_name}",
            "entries": [],
        }
    except OSError as exc:
        return {
            "status": "unknown",
            "reason": f"os_error:{type(exc).__name__}",
            "rel_path": f"runtime/{pth_name}",
            "entries": [],
        }

    missing_entries = [entry for entry in REQUIRED_PTH_ENTRIES if entry not in lines]
    absolute_entries: list[str] = []
    escape_entries: list[str] = []
    enables_site_packages = False
    for line in lines:
        if re.match(r"^import\s+site\b", line, re.IGNORECASE):
            enables_site_packages = True
            continue
        if re.match(r"^import\s+", line, re.IGNORECASE):
            continue
        if re.match(r"^[A-Za-z]:[\\/]|^\\\\|^/", line):
            absolute_entries.append("<redacted_abs_entry>")
            continue
        norm = posixpath.normpath("runtime/" + line.replace("\\", "/"))
        if norm == ".." or norm.startswith("../"):
            escape_entries.append("<redacted_escape_entry>")
    pth_ok = (
        not missing_entries
        and not absolute_entries
        and not escape_entries
        and not enables_site_packages
    )
    return {
        "status": "ok" if pth_ok else "incompatible",
        "rel_path": f"runtime/{pth_name}",
        "missing_entries": missing_entries,
        "has_absolute_paths": bool(absolute_entries),
        "absolute_path_count": len(absolute_entries),
        "has_parent_escape": bool(escape_entries),
        "enables_site_packages": enables_site_packages,
        "entry_count": len(lines),
    }


def check_portable(
    root_dir: str | Path,
    *,
    verify_hashes: bool = False,
    probe_runtime: bool = True,
    probe_external: bool = True,
    python_probe: Callable[[Path, Path], dict[str, Any]] | None = None,
    ffmpeg_probe: Callable[[Path, Path], dict[str, Any]] | None = None,
    fonts_probe: Callable[[Path], dict[str, Any]] | None = None,
    external_probe: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Perform a read-only portable self-check of a workstation directory.

    Parameters
    ----------
    root_dir:
        Any target workstation directory (can be relocated, non-ASCII, contain spaces/brackets).
    verify_hashes:
        When True, computes SHA-256 of existing models against known expected digests.
        Defaults to False (existence + file size only). Never downloads models.
    probe_runtime:
        When True, runs read-only subprocess probes on target's portable Python and bundled FFmpeg.
    probe_external:
        When True, checks optional external NLE/subtitle tools read-only without launching them.
    python_probe, ffmpeg_probe, fonts_probe, external_probe:
        Optional injectable probe callables for deterministic unit testing.
    progress:
        Optional callback receiving short status messages (e.g. written to stderr in CLI).
    """
    log = progress or (lambda _msg: None)
    root = Path(root_dir)
    root_label = root.name or "<workstation>"

    root_kind, _, root_reason = _probe_path(root)
    if root_kind == "dir":
        scan_state, _, scan_reason = _safe_scandir_names(root)
        root_accessible = scan_state == "ok"
        if not root_accessible:
            root_reason = scan_reason
    else:
        root_accessible = False

    core_items: list[dict[str, Any]] = []
    optional_items: list[dict[str, Any]] = []
    model_items: list[dict[str, Any]] = []
    external_items: list[dict[str, Any]] = []

    if not root_accessible:
        root_status = "unknown" if root_kind == "inaccessible" or root_reason == "permission_denied" else "missing"
        core_items.append(
            _make_item(
                item_id="workstation_root",
                section="core_required",
                label="工作站根目录",
                status=root_status,
                rel_path=".",
                details={"accessible": False, "reason": root_reason or root_kind},
                impact="无法读取目标工作站目录，所有本地自检项均无法确认。",
                suggestion=(
                    "请检查目录读取权限或杀毒软件拦截后重试。"
                    if root_status == "unknown"
                    else "请确认传入的工作站目录路径是否存在且完整解压。"
                ),
            )
        )
        return _finalize_report(
            root_label=root_label,
            root_accessible=False,
            verify_hashes=verify_hashes,
            probe_runtime=probe_runtime,
            probe_external=probe_external,
            core_items=core_items,
            optional_items=optional_items,
            model_items=model_items,
            external_items=external_items,
            runtime_modules={},
            onnx_providers=None,
            libass_ready=None,
            fonts_ready=None,
        )

    root_real = os.path.normcase(os.path.realpath(str(root)))

    # 1) Key workstation files & directories
    log("检查核心源码与关键目录...")
    missing_key: list[str] = []
    inaccessible_key: list[str] = []
    redirected_key: list[str] = []
    present_key: list[str] = []
    for rel in KEY_WORKSTATION_FILES:
        target_p = root / rel
        kind, st, reason = _probe_path(target_p)
        if kind == "file" and st is not None and st.st_size > 0:
            if not _is_within_root(target_p, root_real):
                redirected_key.append(rel)
            else:
                present_key.append(rel)
        elif kind == "file" and st is not None and st.st_size == 0:
            missing_key.append(f"{rel}(empty)")
        elif kind == "inaccessible":
            inaccessible_key.append(rel)
        else:
            missing_key.append(rel)
    for rel in KEY_WORKSTATION_DIRS:
        target_p = root / rel
        kind, _, _ = _probe_path(target_p)
        if kind == "dir":
            d_state, _, _ = _safe_scandir_names(target_p)
            if d_state == "ok":
                if not _is_within_root(target_p, root_real):
                    redirected_key.append(f"{rel}/")
                else:
                    present_key.append(f"{rel}/")
            elif d_state == "inaccessible":
                inaccessible_key.append(f"{rel}/")
            else:
                missing_key.append(f"{rel}/")
        elif kind == "inaccessible":
            inaccessible_key.append(f"{rel}/")
        else:
            missing_key.append(f"{rel}/")

    if inaccessible_key and not missing_key and not redirected_key:
        kf_status = "unknown"
        kf_impact = f"部分关键文件/目录无读取权限（{len(inaccessible_key)} 项），无法确认核心完整性。"
        kf_sugg = "请检查工作站目录及子目录的读取权限后重新自检。"
    elif missing_key:
        kf_status = "missing"
        kf_impact = f"缺少 {len(missing_key)} 个工作站关键文件或目录，核心流程可能无法启动。"
        kf_sugg = "请重新完整复制或解压便携工作站包，避免只拷贝部分文件。"
    elif redirected_key:
        kf_status = "incompatible"
        kf_impact = f"检测到 {len(redirected_key)} 个关键文件/目录通过符号链接或目录联接指向目标目录外部，脱离原机器后将失效。"
        kf_sugg = "请将符号链接/目录联接替换为目标目录内的真实文件副本。"
    else:
        kf_status = "ok"
        kf_impact = ""
        kf_sugg = ""
    core_items.append(
        _make_item(
            item_id="key_files",
            section="core_required",
            label="工作站关键文件与目录",
            status=kf_status,
            rel_path=".",
            details={
                "expected_count": len(KEY_WORKSTATION_FILES) + len(KEY_WORKSTATION_DIRS),
                "present_count": len(present_key),
                "missing_items": missing_key,
                "inaccessible_items": inaccessible_key,
                "redirected_items": redirected_key,
            },
            impact=kf_impact,
            suggestion=kf_sugg,
        )
    )

    # 2) Portable Python runtime + _pth relocation check + optional live probe
    log("检查便携 Python 运行时...")
    py_exe = root / "runtime" / "python.exe"
    pyw_exe = root / "runtime" / "pythonw.exe"
    py_kind, py_stat, py_reason = _probe_path(py_exe)
    pyw_kind, _, _ = _probe_path(pyw_exe)
    pyw_present = pyw_kind == "file" and _is_within_root(pyw_exe, root_real)
    pth_info = _check_pth_file(root)
    py_probe_result: dict[str, Any] | None = None
    runtime_modules: dict[str, bool] = {}
    external_imports: list[str] = []
    onnx_providers: list[str] | None = None
    onnx_probe_error = ""

    if py_kind == "inaccessible":
        py_status = "unknown"
        py_impact = "runtime/python.exe 不可访问，无法确认便携 Python 环境。"
        py_sugg = "请检查 runtime 目录权限或杀毒软件是否隔离了 python.exe。"
        py_details: dict[str, Any] = {"reason": py_reason, "pth": pth_info, "pythonw_present": pyw_present}
    elif py_kind != "file":
        py_status = "missing"
        py_impact = "缺少便携 Python（runtime/python.exe），工作站脚本和界面均无法独立运行。"
        py_sugg = "请恢复完整的 runtime/ 目录（含 python.exe、python313.dll 与 ._pth 文件）。"
        py_details = {"reason": py_reason, "pth": pth_info, "pythonw_present": pyw_present}
    elif py_stat is not None and py_stat.st_size == 0:
        py_status = "corrupted"
        py_impact = "runtime/python.exe 文件为空（0 字节），无法执行。"
        py_sugg = "请从原始便携包重新恢复 runtime/python.exe。"
        py_details = {"size": 0, "pth": pth_info, "pythonw_present": pyw_present}
    elif not _is_within_root(py_exe, root_real):
        py_status = "incompatible"
        py_impact = "runtime/python.exe 通过符号链接或目录联接指向目标目录外部，并非真正独立的便携运行时。"
        py_sugg = "请将完整的嵌入式 Python runtime/ 复制到目标目录内。"
        py_details = {"size": py_stat.st_size if py_stat else None, "redirected": True, "pth": pth_info, "pythonw_present": pyw_present}
    else:
        py_details = {"size": py_stat.st_size if py_stat else None, "pth": pth_info, "pythonw_present": pyw_present}
        if probe_runtime:
            probe_fn = python_probe or _default_python_probe
            py_probe_result = probe_fn(py_exe, root)
            if py_probe_result.get("ok"):
                pdata = py_probe_result.get("data") or {}
                py_details["python_version"] = pdata.get("version", "unknown")
                runtime_in_root = bool(pdata.get("runtime_in_root", True))
                py_details["runtime_in_root"] = runtime_in_root
                runtime_modules = dict(pdata.get("modules") or {})
                external_imports = [str(m) for m in (pdata.get("external_imports") or [])]
                if external_imports:
                    py_details["external_imports"] = external_imports
                onnx_providers = pdata.get("onnx_providers")
                onnx_probe_error = str(pdata.get("onnx_error") or "")
                py_details["probed"] = True
                if not runtime_in_root:
                    py_status = "incompatible"
                    py_impact = "便携 Python 探测到解释器或前缀落在目标目录外部，可能被全局 Python 掩盖。"
                    py_sugg = "请检查 runtime/ 是否为完整独立的嵌入式 Python，避免使用指向全局 Python 的启动器或虚拟环境。"
                elif pth_info["status"] == "ok":
                    py_status = "ok"
                    py_impact = ""
                    py_sugg = ""
                elif pth_info["status"] == "unknown":
                    py_status = "unknown"
                    py_impact = "Python 可运行但 ._pth 配置无法读取，目录搬迁后可能找不到依赖。"
                    py_sugg = "请检查 runtime/*._pth 文件读取权限。"
                else:
                    py_status = "incompatible"
                    py_impact = "runtime/._pth 缺少便携相对路径、越级指向外部、启用了全局 site-packages 或包含硬编码绝对路径，搬迁目录后可能导入失败或被宿主 Python 掩盖。"
                    py_sugg = "请确保 runtime/python313._pth 仅包含 ..、../vendor、../audio_vendor、../ui_vendor 等目录内相对路径且未启用 import site。"
            else:
                py_details["probed"] = False
                py_details["probe_reason"] = str(py_probe_result.get("reason") or "probe_failed")
                if py_probe_result.get("stderr_hint"):
                    py_details["stderr_hint"] = _sanitize_text(str(py_probe_result["stderr_hint"]), root)
                py_status = "unknown"
                py_impact = "检测到 runtime/python.exe，但运行时只读探测失败，无法确认便携解释器可用性。"
                py_sugg = "请手动运行 .\\runtime\\python.exe -V 排查是否缺少 VC++ 运行库或被系统策略拦截。"
        else:
            py_details["probed"] = False
            if pth_info["status"] == "ok":
                py_status = "ok"
                py_impact = ""
                py_sugg = ""
            elif pth_info["status"] == "unknown":
                py_status = "unknown"
                py_impact = "无法读取 runtime/._pth 配置。"
                py_sugg = "请检查 runtime 目录权限。"
            else:
                py_status = "incompatible"
                py_impact = "runtime/._pth 缺少便携相对路径、越级指向外部、启用了全局 site-packages 或含绝对路径，目录搬迁兼容性异常。"
                py_sugg = "请恢复原始 runtime/python313._pth 相对路径配置。"

    core_items.append(
        _make_item(
            item_id="portable_python",
            section="core_required",
            label="便携 Python 与相对路径配置",
            status=py_status,
            rel_path="runtime/python.exe",
            details=py_details,
            impact=py_impact,
            suggestion=py_sugg,
        )
    )

    # 3) Qt / PySide6 plugins
    log("检查 Qt / PySide6 插件...")
    pyside_dir = root / "ui_vendor" / "PySide6"
    qt_platform_dir = pyside_dir / "plugins" / "platforms"
    qwin_dll = qt_platform_dir / "qwindows.dll"
    qoff_dll = qt_platform_dir / "qoffscreen.dll"

    pyside_kind, _, pyside_reason = _probe_path(pyside_dir)
    qwin_kind, _, qwin_reason = _probe_path(qwin_dll)
    qoff_kind, _, _ = _probe_path(qoff_dll)
    imgfmt_state, imgfmt_names, _ = _safe_scandir_names(pyside_dir / "plugins" / "imageformats")
    qt_redirected = (
        (pyside_kind == "dir" and not _is_within_root(pyside_dir, root_real))
        or (qwin_kind == "file" and not _is_within_root(qwin_dll, root_real))
    )
    pyside_external = "PySide6" in external_imports

    if pyside_kind == "inaccessible" or qwin_kind == "inaccessible":
        qt_status = "unknown"
        qt_impact = "ui_vendor/PySide6 插件目录不可读取，无法确认桌面界面可用性。"
        qt_sugg = "请检查 ui_vendor 目录权限。"
    elif pyside_kind != "dir" or qwin_kind != "file":
        qt_status = "missing"
        qt_impact = "缺少 PySide6 或 qwindows.dll 平台插件，歌紡ぎ桌面界面将无法启动（仍可尝试命令行工具）。"
        qt_sugg = "请恢复完整的 ui_vendor/PySide6/ 目录（含 plugins/platforms/qwindows.dll）。"
    elif qt_redirected or pyside_external:
        qt_status = "incompatible"
        qt_impact = "PySide6 指向或加载自目标目录外部，脱离当前机器后桌面界面可能无法启动。"
        qt_sugg = "请确保 ui_vendor/PySide6/ 为目标目录内的完整独立副本，不依赖全局 Python 或源码目录。"
    elif probe_runtime and runtime_modules and runtime_modules.get("PySide6") is False:
        qt_status = "corrupted"
        qt_impact = "检测到 PySide6 文件，但便携 Python 导入 PySide6 失败，桌面界面无法启动。"
        qt_sugg = "请确认 ui_vendor 完整且系统已安装 Microsoft Visual C++ 2015-2022 Redistributable (x64)。"
    else:
        qt_status = "ok"
        qt_impact = ""
        qt_sugg = ""

    core_items.append(
        _make_item(
            item_id="qt_plugins",
            section="core_required",
            label="Qt (PySide6) 界面插件",
            status=qt_status,
            rel_path="ui_vendor/PySide6/plugins/platforms/qwindows.dll",
            details={
                "pyside6_present": pyside_kind == "dir",
                "qwindows_dll": qwin_kind == "file",
                "qoffscreen_dll": qoff_kind == "file",
                "imageformats_count": len(imgfmt_names) if imgfmt_state == "ok" else 0,
                "import_verified": runtime_modules.get("PySide6") if runtime_modules else None,
                "redirected": qt_redirected or pyside_external,
                "reason": qwin_reason or pyside_reason,
            },
            impact=qt_impact,
            suggestion=qt_sugg,
        )
    )

    # 4) Bundled FFmpeg + libass
    log("检查内置 FFmpeg 与 libass 滤镜...")
    ff_state, ff_path, ff_reason = _find_bundled_ffmpeg(root)
    ff_rel = str(ff_path.relative_to(root)).replace("\\", "/") if ff_path is not None else "audio_vendor/imageio_ffmpeg/binaries"
    libass_ready: bool | None = None
    ff_details: dict[str, Any] = {}

    if ff_state == "inaccessible":
        ff_status = "unknown"
        ff_details = {"reason": ff_reason}
        ff_impact = "FFmpeg 所在目录无读取权限，无法确认音视频处理与 ASS 渲染能力。"
        ff_sugg = "请检查 audio_vendor/imageio_ffmpeg 目录权限。"
    elif ff_state != "found" or ff_path is None:
        ff_status = "missing"
        ff_details = {"reason": ff_reason}
        ff_impact = "未在工作站目录中找到便携 FFmpeg，音轨解码、字幕预览与成片导出均不可用。"
        ff_sugg = "请恢复 audio_vendor/imageio_ffmpeg/binaries/ 下的内置 ffmpeg.exe。"
    elif not _is_within_root(ff_path, root_real):
        ff_status = "incompatible"
        ff_details = {"redirected": True}
        ff_impact = "便携 FFmpeg 通过符号链接指向目标目录外部，脱离当前机器后将失效。"
        ff_sugg = "请将真实的内置 ffmpeg.exe 复制到 audio_vendor/imageio_ffmpeg/binaries/ 目录内。"
    else:
        _, ff_stat, _ = _probe_path(ff_path)
        ff_details = {"size": ff_stat.st_size if ff_stat else None}
        if ff_stat is not None and ff_stat.st_size == 0:
            ff_status = "corrupted"
            ff_impact = "便携 FFmpeg 文件大小为 0 字节，已损坏。"
            ff_sugg = "请重新恢复完整的内置 ffmpeg.exe。"
        elif probe_runtime:
            fprobe_fn = ffmpeg_probe or _default_ffmpeg_probe
            fres = fprobe_fn(ff_path, root)
            if fres.get("ok"):
                ff_details["version"] = fres.get("version", "unknown")
                ff_details["libass_ass"] = bool(fres.get("libass_ass"))
                ff_details["libass_subtitles"] = bool(fres.get("libass_subtitles"))
                libass_ready = bool(fres.get("libass_ass") or fres.get("libass_subtitles"))
                if libass_ready:
                    ff_status = "ok"
                    ff_impact = ""
                    ff_sugg = ""
                else:
                    ff_status = "incompatible"
                    ff_impact = "内置 FFmpeg 缺少 libass（ass/subtitles 滤镜），无法烧录 ASS 字幕或执行字幕像素质检。"
                    ff_sugg = "请更换带 libass 支持的 FFmpeg 便携版本。"
            else:
                ff_details["probe_reason"] = str(fres.get("reason") or "probe_failed")
                ff_status = "unknown"
                ff_impact = "找到便携 FFmpeg 但探测失败，无法确认 libass 支持状态。"
                ff_sugg = "请检查安全软件拦截或手动运行内置 ffmpeg -filters 验证。"
        else:
            ff_details["probed"] = False
            ff_status = "ok"
            ff_impact = ""
            ff_sugg = ""

    core_items.append(
        _make_item(
            item_id="ffmpeg_libass",
            section="core_required",
            label="内置 FFmpeg 与 libass 字幕引擎",
            status=ff_status,
            rel_path=ff_rel,
            details=ff_details,
            impact=ff_impact,
            suggestion=ff_sugg,
        )
    )

    # 5) Core text & numeric vendor libraries
    missing_pkgs: list[str] = []
    inaccessible_pkgs: list[str] = []
    redirected_pkgs: list[str] = []
    for base_dir, pkg in REQUIRED_VENDOR_PACKAGES:
        pkg_path = root / base_dir / pkg
        kind, _, _ = _probe_path(pkg_path)
        if kind == "inaccessible":
            inaccessible_pkgs.append(f"{base_dir}/{pkg}")
        elif kind == "dir":
            d_state, d_names, _ = _safe_scandir_names(pkg_path)
            if d_state == "inaccessible":
                inaccessible_pkgs.append(f"{base_dir}/{pkg}")
            elif d_state != "ok" or not d_names:
                missing_pkgs.append(f"{base_dir}/{pkg}")
            elif not _is_within_root(pkg_path, root_real):
                redirected_pkgs.append(f"{base_dir}/{pkg}")
        elif kind == "file":
            if not _is_within_root(pkg_path, root_real):
                redirected_pkgs.append(f"{base_dir}/{pkg}")
        else:
            missing_pkgs.append(f"{base_dir}/{pkg}")
    external_vendor_pkgs = [
        pkg for _, pkg in REQUIRED_VENDOR_PACKAGES if pkg in external_imports
    ]
    failed_imports = [
        pkg
        for _, pkg in REQUIRED_VENDOR_PACKAGES
        if runtime_modules and runtime_modules.get(pkg) is False and pkg not in external_vendor_pkgs
    ]
    if inaccessible_pkgs and not missing_pkgs and not redirected_pkgs and not external_vendor_pkgs:
        pkg_status = "unknown"
        pkg_impact = f"部分内置依赖目录不可读（{len(inaccessible_pkgs)} 项），无法确认读音注音与图像处理依赖。"
        pkg_sugg = "请检查 vendor/ 与 audio_vendor/ 目录权限。"
    elif missing_pkgs:
        pkg_status = "missing"
        pkg_impact = f"缺少内置依赖（{', '.join(missing_pkgs)}），假名分词、罗马音转换或字幕排版将失败。"
        pkg_sugg = "请恢复完整的 vendor/ 与 audio_vendor/ 目录。"
    elif redirected_pkgs or external_vendor_pkgs:
        bad_list = redirected_pkgs + [p for p in external_vendor_pkgs if p not in redirected_pkgs]
        pkg_status = "incompatible"
        pkg_impact = f"内置依赖指向或加载自目标目录外部（{', '.join(bad_list)}），存在被全局 Python 或源码目录掩盖的风险。"
        pkg_sugg = "请确保 vendor/ 与 audio_vendor/ 内均为独立副本，不依赖宿主环境。"
    elif failed_imports:
        pkg_status = "corrupted"
        pkg_impact = f"内置依赖导入失败（{', '.join(failed_imports)}），对应核心模块无法运行。"
        pkg_sugg = "请检查对应依赖目录是否损坏或缺少本地二进制库。"
    else:
        pkg_status = "ok"
        pkg_impact = ""
        pkg_sugg = ""

    core_items.append(
        _make_item(
            item_id="core_vendor_libs",
            section="core_required",
            label="核心便携依赖（分词/注音/字体度量/音频数值）",
            status=pkg_status,
            rel_path="vendor",
            details={
                "missing_packages": missing_pkgs,
                "inaccessible_packages": inaccessible_pkgs,
                "redirected_packages": redirected_pkgs,
                "external_imports": external_vendor_pkgs,
                "failed_imports": failed_imports,
            },
            impact=pkg_impact,
            suggestion=pkg_sugg,
        )
    )

    # 6) Fonts check (read-only, no raw host paths leaked)
    log("检查常用日语字幕字库...")
    fnt_probe_fn = fonts_probe or _default_fonts_probe
    try:
        font_info = fnt_probe_fn(root)
    except PermissionError:
        font_info = {"inaccessible": True, "available_families": [], "missing_families": [f for f, _ in COMMON_JP_FONTS], "sources": {}}
    except OSError:
        font_info = {"inaccessible": True, "available_families": [], "missing_families": [f for f, _ in COMMON_JP_FONTS], "sources": {}}

    avail_fonts = list(font_info.get("available_families") or [])
    fonts_inaccessible = bool(font_info.get("inaccessible"))
    fonts_ready: bool | None
    if avail_fonts:
        font_status = "ok"
        fonts_ready = True
        font_impact = ""
        font_sugg = ""
    elif fonts_inaccessible:
        font_status = "unknown"
        fonts_ready = None
        font_impact = "字库目录不可读取，无法确认常用日语字幕字体是否可用。"
        font_sugg = "请检查系统字体目录读取权限或在工作站内配置字体。"
    else:
        font_status = "missing"
        fonts_ready = False
        font_impact = "未检测到常用日语字幕字体（如 Meiryo / Yu Gothic / MS Gothic），ASS 渲染可能触发缺字回退或越界。"
        font_sugg = "建议安装日语字体（如 Meiryo、Yu Gothic、Noto Sans JP），或在字幕样式中选择本机已安装字体。"

    core_items.append(
        _make_item(
            item_id="japanese_fonts",
            section="core_required",
            label="常用日语字幕字库",
            status=font_status,
            rel_path=None,
            details={
                "available_families": avail_fonts,
                "missing_families": list(font_info.get("missing_families") or []),
                "sources": dict(font_info.get("sources") or {}),
                "bundled_font_count": int(font_info.get("bundled_font_count") or 0),
                "system_fonts_checked": bool(font_info.get("system_fonts_checked", False)),
            },
            impact=font_impact,
            suggestion=font_sugg,
        )
    )

    # === Section 2: Optional features (never block core_ready) ===
    log("检查可选音频/GPU/MAD 运行时...")
    ort_cpu_dir = root / "audio_vendor" / "onnxruntime"
    ort_gpu_dir = root / "gpu_vendor" / "onnxruntime"
    ort_cpu_kind, _, ort_cpu_reason = _probe_path(ort_cpu_dir)
    ort_gpu_kind, _, ort_gpu_reason = _probe_path(ort_gpu_dir)
    ort_cpu_redirected = ort_cpu_kind == "dir" and not _is_within_root(ort_cpu_dir, root_real)
    ort_gpu_redirected = ort_gpu_kind == "dir" and not _is_within_root(ort_gpu_dir, root_real)
    ort_external = ("onnxruntime" in external_imports) or ("ort_backend" in external_imports)

    if ort_cpu_kind == "inaccessible":
        ort_status = "unknown"
        ort_impact = "audio_vendor/onnxruntime 不可读取，无法确认本地 AI 推理运行时。"
        ort_sugg = "请检查 audio_vendor/onnxruntime 目录权限。"
    elif ort_cpu_kind != "dir" and ort_gpu_kind != "dir":
        ort_status = "missing"
        ort_impact = "未检测到便携 ONNX Runtime，人声分离、听音核对与 MAD 视觉分析不可用（基础歌词与 ASS 流程不受影响）。"
        ort_sugg = "如需使用本地 AI 功能，请恢复 audio_vendor/onnxruntime 目录。"
    elif ort_cpu_redirected or (ort_gpu_redirected and ort_cpu_kind != "dir") or ort_external:
        ort_status = "incompatible"
        ort_impact = "ONNX Runtime 指向或加载自目标目录外部，可能被全局 Python 或源码目录掩盖（不影响基础工作流）。"
        ort_sugg = "请将独立的 audio_vendor/onnxruntime 复制到目标目录内。"
    elif probe_runtime:
        if onnx_providers is None:
            ort_status = "unknown"
            ort_impact = "检测到 ONNX Runtime 文件，但探测提供器失败，本地 AI 推理状态未知（不影响基础工作流）。"
            ort_sugg = "请检查 VC++ 运行库或运行便携 Python 导入 ort_backend 排查原因。"
        elif "CPUExecutionProvider" in onnx_providers or len(onnx_providers) > 0:
            ort_status = "ok"
            ort_impact = ""
            ort_sugg = ""
        else:
            ort_status = "corrupted"
            ort_impact = "ONNX Runtime 未返回任何可用执行提供器，本地 AI 推理不可用（不影响基础工作流）。"
            ort_sugg = "请重新恢复 audio_vendor/onnxruntime。"
    else:
        ort_status = "ok"
        ort_impact = ""
        ort_sugg = ""

    cpu_fallback_ready = ort_status == "ok" and (
        not probe_runtime
        or bool(onnx_providers and "CPUExecutionProvider" in onnx_providers)
    )
    optional_items.append(
        _make_item(
            item_id="onnx_audio_runtime",
            section="optional_features",
            label="ONNX 音频/AI 运行时提供器",
            status=ort_status,
            rel_path="audio_vendor/onnxruntime",
            details={
                "audio_vendor_ort_present": ort_cpu_kind == "dir" and not ort_cpu_redirected,
                "gpu_vendor_ort_present": ort_gpu_kind == "dir" and not ort_gpu_redirected,
                "providers": list(onnx_providers) if (ort_status == "ok" and onnx_providers is not None) else None,
                "probe_error": onnx_probe_error,
                "cpu_available": bool(cpu_fallback_ready and onnx_providers),
                "redirected": ort_cpu_redirected or ort_external,
                "optional": True,
            },
            impact=ort_impact,
            suggestion=ort_sugg,
        )
    )

    # GPU acceleration (strictly optional — CPU-only is completely fine)
    gpu_providers = [
        p
        for p in (onnx_providers or [])
        if (not ort_external) and p in ("CUDAExecutionProvider", "DmlExecutionProvider")
    ]
    if ort_gpu_kind == "inaccessible":
        gpu_status = "unknown"
        gpu_impact = (
            "gpu_vendor/onnxruntime 目录不可读取，无法确认 GPU 加速包状态（会自动回退 CPU，不影响基础工作流）。"
            if cpu_fallback_ready
            else "gpu_vendor/onnxruntime 目录不可读取，且本地 CPU ONNX 运行时未就绪（不影响基础歌词/ASS/视频导出）。"
        )
        gpu_sugg = "请检查 gpu_vendor 目录权限。"
    elif ort_gpu_redirected or ort_external:
        gpu_status = "incompatible"
        gpu_impact = "gpu_vendor/onnxruntime 指向或加载自目标目录外部，无法代表独立部署包的 GPU 加速状态（不影响基础工作流）。"
        gpu_sugg = "如需独立 GPU 加速，请将真实的 gpu_vendor/onnxruntime 复制到目标目录内；纯 CPU 环境也可直接工作。"
    elif ort_status == "ok" and probe_runtime and onnx_providers is not None:
        if gpu_providers:
            gpu_status = "ok"
            gpu_impact = ""
            gpu_sugg = ""
        else:
            gpu_status = "missing"
            gpu_impact = "未启用 CUDA/DirectML GPU 加速，AI 分离与视觉分析将使用 CPU 运行（速度较慢，但不影响基础工作流）。"
            gpu_sugg = "如需加速，请确认显卡驱动支持 DirectML/CUDA 并保留 gpu_vendor/onnxruntime。"
    elif ort_gpu_kind == "dir":
        gpu_status = "unknown" if probe_runtime else "ok"
        gpu_impact = (
            "检测到 gpu_vendor 目录但未能通过运行时探测确认 GPU 提供器（不影响基础工作流）。"
            if probe_runtime
            else ""
        )
        gpu_sugg = "开启运行时探测以确认 DirectML/CUDA 实际可用性。" if probe_runtime else ""
    else:
        gpu_status = "missing"
        gpu_impact = (
            "未配置独立 GPU 加速包，将以 CPU 模式运行可选 AI 推理（不影响基础工作流）。"
            if cpu_fallback_ready
            else "未配置独立 GPU 加速包，且本地 CPU ONNX 运行时未就绪；基础歌词、字幕与视频导出仍可独立运行。"
        )
        gpu_sugg = "纯 CPU 环境可直接工作；有独立显卡时可按需补充 gpu_vendor。"

    optional_items.append(
        _make_item(
            item_id="gpu_acceleration",
            section="optional_features",
            label="GPU 硬件加速 (DirectML / CUDA)",
            status=gpu_status,
            rel_path="gpu_vendor/onnxruntime",
            details={
                "gpu_vendor_present": ort_gpu_kind == "dir" and not ort_gpu_redirected,
                "gpu_providers": gpu_providers if ort_status == "ok" else [],
                "fallback_to_cpu": cpu_fallback_ready,
                "redirected": ort_gpu_redirected or ort_external,
                "optional": True,
            },
            impact=gpu_impact,
            suggestion=gpu_sugg,
        )
    )

    # Optional UI assets / drag-drop helper
    dnd_kind, _, _ = _probe_path(root / "vendor" / "tkinterdnd2")
    assets_kind, _, _ = _probe_path(root / "ui_assets")
    if dnd_kind == "inaccessible" or assets_kind == "inaccessible":
        extras_status = "unknown"
        extras_impact = "部分可选界面辅助资源不可读取（不影响核心工作流）。"
        extras_sugg = "请检查 ui_assets/ 与 vendor/tkinterdnd2 目录权限。"
    elif assets_kind == "dir":
        extras_status = "ok"
        extras_impact = ""
        extras_sugg = ""
    else:
        extras_status = "missing"
        extras_impact = "缺少 ui_assets 图标/静态资源目录，界面图标可能显示简化样式（不影响核心功能）。"
        extras_sugg = "如需完整视觉图标，请恢复 ui_assets/ 目录。"

    optional_items.append(
        _make_item(
            item_id="optional_ui_assets",
            section="optional_features",
            label="界面静态资源与拖拽辅助",
            status=extras_status,
            rel_path="ui_assets",
            details={
                "ui_assets_present": assets_kind == "dir",
                "tkinterdnd2_present": dnd_kind == "dir",
                "optional": True,
            },
            impact=extras_impact,
            suggestion=extras_sugg,
        )
    )

    # === Section 3: Models (existence + size by default; optional --verify-hashes) ===
    log("检查本地 AI 模型（只读，不触发下载）..." if not verify_hashes else "检查本地 AI 模型并校验 SHA-256...")
    models_root_kind, _, models_root_reason = _probe_path(root / "models")
    models_root_inaccessible = models_root_kind == "inaccessible"
    if models_root_kind == "dir":
        ms_state, _, ms_reason = _safe_scandir_names(root / "models")
        if ms_state == "inaccessible":
            models_root_inaccessible = True
            models_root_reason = ms_reason

    mad_models_dir_kind, _, mad_models_dir_reason = _probe_path(root / "models" / "mad")
    mad_models_inaccessible = mad_models_dir_kind == "inaccessible"
    if mad_models_dir_kind == "dir":
        mm_state, _, mm_reason = _safe_scandir_names(root / "models" / "mad")
        if mm_state == "inaccessible":
            mad_models_inaccessible = True
            mad_models_dir_reason = mm_reason

    for spec in _model_catalog():
        rel_path = spec["rel_path"]
        model_path = root / rel_path
        expected_size = int(spec["expected_size"])
        expected_sha = str(spec["expected_sha256"])
        group = spec["group"]

        if models_root_inaccessible or (group == "mad" and mad_models_inaccessible):
            model_items.append(
                _make_item(
                    item_id=spec["id"],
                    section="models",
                    label=spec["label"],
                    status="unknown",
                    rel_path=rel_path,
                    details={
                        "group": group,
                        "capability": spec["capability"],
                        "expected_size": expected_size,
                        "reason": mad_models_dir_reason if group == "mad" and mad_models_inaccessible else models_root_reason,
                        "hash_verified": False,
                        "optional": True,
                    },
                    impact=f"模型目录无读取权限，无法确认 {spec['name']} 状态（不影响基础歌词/ASS 流程）。",
                    suggestion="请检查 models/ 目录权限后重新自检。",
                )
            )
            continue

        kind, st, reason = _probe_path(model_path)
        if kind == "inaccessible":
            m_status = "unknown"
            m_details = {
                "group": group,
                "capability": spec["capability"],
                "expected_size": expected_size,
                "reason": reason,
                "hash_verified": False,
                "optional": True,
            }
            m_impact = f"模型文件 {spec['name']} 不可读取，对应 AI 功能状态未知。"
            m_sugg = "请检查文件权限或解除占用后重试。"
        elif kind != "file" or st is None:
            m_status = "missing"
            m_details = {
                "group": group,
                "capability": spec["capability"],
                "expected_size": expected_size,
                "actual_size": None,
                "hash_verified": False,
                "optional": True,
            }
            m_impact = f"缺少可选模型 {spec['name']}，{spec['label']} 对应功能不可用（不影响基础工作流）。"
            m_sugg = f"如需该功能，请在联网环境下通过工作站手动下载 {rel_path}，或从完整便携包拷贝。"
        elif not _is_within_root(model_path, root_real):
            m_status = "incompatible"
            m_details = {
                "group": group,
                "capability": spec["capability"],
                "expected_size": expected_size,
                "actual_size": int(st.st_size),
                "redirected": True,
                "hash_verified": False,
                "optional": True,
            }
            m_impact = f"可选模型 {spec['name']} 通过符号链接指向目标目录外部，脱离当前机器后对应 AI 功能将失效（不影响基础工作流）。"
            m_sugg = f"请将真实的 {rel_path} 文件复制到目标目录内。"
        else:
            actual_size = int(st.st_size)
            size_ok = actual_size == expected_size
            m_details = {
                "group": group,
                "capability": spec["capability"],
                "expected_size": expected_size,
                "actual_size": actual_size,
                "size_match": size_ok,
                "hash_verified": False,
                "optional": True,
            }
            if not size_ok:
                m_status = "corrupted"
                m_details["reason"] = "empty_file" if actual_size == 0 else "size_mismatch"
                m_impact = f"模型 {spec['name']} 大小异常（实测 {actual_size} B，预期 {expected_size} B），推理将失败或报错。"
                m_sugg = f"请删除损坏的 {rel_path} 后重新下载或从可信便携包恢复。"
            elif verify_hashes:
                log(f"校验模型哈希: {rel_path}")
                actual_sha, hash_err = _sha256_file(model_path)
                if actual_sha is None:
                    m_status = "unknown"
                    m_details["reason"] = hash_err
                    m_impact = f"读取模型 {spec['name']} 计算哈希失败，完整性未知。"
                    m_sugg = "请检查磁盘健康状态或文件权限后重试。"
                elif expected_sha and actual_sha != expected_sha:
                    m_status = "corrupted"
                    m_details["hash_verified"] = True
                    m_details["hash_match"] = False
                    m_details["reason"] = "sha256_mismatch"
                    m_details["expected_sha256_prefix"] = expected_sha[:12]
                    m_details["actual_sha256_prefix"] = actual_sha[:12]
                    m_impact = f"模型 {spec['name']} SHA-256 校验不匹配，文件已损坏或被篡改。"
                    m_sugg = f"请替换损坏的 {rel_path} 并重新校验。"
                else:
                    m_status = "ok"
                    m_details["hash_verified"] = True
                    m_details["hash_match"] = True
                    m_impact = ""
                    m_sugg = ""
            else:
                m_status = "ok"
                m_impact = ""
                m_sugg = ""

        model_items.append(
            _make_item(
                item_id=spec["id"],
                section="models",
                label=spec["label"],
                status=m_status,
                rel_path=rel_path,
                details=m_details,
                impact=m_impact,
                suggestion=m_sugg,
            )
        )

    # === Section 4: External tools (strictly optional, never launched, no host paths leaked) ===
    log("检查可选外部软件（只读，不启动程序）...")
    ext_probe_fn = external_probe or _default_external_tool_probe
    for spec in _external_tool_specs():
        key = spec["key"]
        label = spec["label"]
        stage = spec["stage"]
        if not probe_external:
            external_items.append(
                _make_item(
                    item_id=f"ext_{key}",
                    section="external_tools",
                    label=label,
                    status="not_checked",
                    rel_path=None,
                    details={"stage": stage, "optional": True, "detected": None, "source": "skipped"},
                    impact="",
                    suggestion="",
                )
            )
            continue
        try:
            eres = ext_probe_fn(spec)
        except Exception:
            eres = {"status": "unknown", "source": "none", "reason": "probe_error"}

        est = str(eres.get("status") or "unknown")
        esrc = str(eres.get("source") or "none")
        ereason = str(eres.get("reason") or "")
        if est == "ok":
            e_impact = ""
            e_sugg = ""
        elif est == "unknown":
            e_impact = f"外部软件 {label} 探测失败（状态未知），不影响歌紡ぎ基础工作流。"
            e_sugg = f"如需在「{stage}」阶段使用 {label}，可在工作站工具设置中手动指定。"
        else:
            est = "missing"
            e_impact = f"未检测到可选外部软件 {label}（{stage}），不影响歌紡ぎ基础工作流。"
            if key == "nicokara":
                e_sugg = "可直接使用歌紡ぎ内置 Nico/ASS 字幕与视频导出；如需外部 N3 精修再自行安装。"
            elif key in ("after_effects", "premiere", "audition", "davinci"):
                e_sugg = f"仅在需要 {label} 精修/后期时安装；工作站可直接完成独立工程与字幕生成。"
            else:
                e_sugg = f"按需安装 {label} 即可，未安装时可用工作站内置流程替代。"

        external_items.append(
            _make_item(
                item_id=f"ext_{key}",
                section="external_tools",
                label=label,
                status=est,
                rel_path=None,
                details={
                    "stage": stage,
                    "optional": True,
                    "detected": est == "ok",
                    "detection_source": esrc,
                    "reason": ereason,
                },
                impact=e_impact,
                suggestion=e_sugg,
            )
        )

    report = _finalize_report(
        root_label=root_label,
        root_accessible=True,
        verify_hashes=verify_hashes,
        probe_runtime=probe_runtime,
        probe_external=probe_external,
        core_items=core_items,
        optional_items=optional_items,
        model_items=model_items,
        external_items=external_items,
        runtime_modules=runtime_modules,
        onnx_providers=onnx_providers,
        libass_ready=libass_ready,
        fonts_ready=fonts_ready,
    )

    marker = root / "portable-edition.json"
    try:
        if marker.resolve() == marker.absolute() and marker.is_file() and marker.stat().st_size <= 4096:
            data = json.loads(marker.read_text(encoding="utf8"))
            if isinstance(data, dict) and data.get("edition") == "editing-lite":
                report["edition"] = {
                    "name": "editing-lite",
                    "note": "轻量编辑版省略可选 ONNX；基础检查及下方模型实际状态不变。不会自动下载模型。",
                }
    except (OSError, ValueError, RuntimeError):
        pass
    return report


def _section_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"ok": 0, "missing": 0, "corrupted": 0, "incompatible": 0, "unknown": 0, "not_checked": 0}
    for item in items:
        st = item.get("status", "unknown")
        counts[st] = counts.get(st, 0) + 1
    return counts


def _finalize_report(
    *,
    root_label: str,
    root_accessible: bool,
    verify_hashes: bool,
    probe_runtime: bool,
    probe_external: bool,
    core_items: list[dict[str, Any]],
    optional_items: list[dict[str, Any]],
    model_items: list[dict[str, Any]],
    external_items: list[dict[str, Any]],
    runtime_modules: dict[str, bool],
    onnx_providers: list[str] | None,
    libass_ready: bool | None,
    fonts_ready: bool | None,
) -> dict[str, Any]:
    by_id = {
        item["id"]: item
        for group in (core_items, optional_items, model_items, external_items)
        for item in group
    }

    def _st(item_id: str) -> str:
        item = by_id.get(item_id)
        return item["status"] if item else "missing"

    # Core workflow readiness depends ONLY on core_required items (never Adobe/GPU/N3/optional AI models).
    # Note: missing Japanese fonts degrades rendering quality (warned clearly) rather than crashing CLI/Python,
    # whereas key_files, portable_python, core_vendor_libs, qt_plugins, ffmpeg_libass are strict core essentials.
    hard_core_ids = ("key_files", "portable_python", "qt_plugins", "ffmpeg_libass", "core_vendor_libs")
    if not root_accessible:
        core_ready = False
    else:
        core_ready = all(_st(cid) == "ok" for cid in hard_core_ids)

    core_has_unknown = any(item["status"] == "unknown" for item in core_items)
    core_has_missing_or_bad = any(
        item["status"] in ("missing", "corrupted", "incompatible") for item in core_items
    )

    if not root_accessible:
        overall_status = "unknown" if core_has_unknown else "incomplete"
    elif core_ready and not core_has_missing_or_bad and not core_has_unknown:
        overall_status = "ready"
    elif core_ready:
        overall_status = "degraded"
    elif core_has_unknown and not any(
        _st(cid) in ("missing", "corrupted", "incompatible") for cid in hard_core_ids
    ):
        overall_status = "unknown"
    else:
        overall_status = "incomplete"

    capabilities = _build_capabilities(
        root_accessible=root_accessible,
        by_id=by_id,
        model_items=model_items,
        external_items=external_items,
        onnx_providers=onnx_providers,
        libass_ready=libass_ready,
        fonts_ready=fonts_ready,
    )

    all_items = [*core_items, *optional_items, *model_items, *external_items]
    missing_list = [
        {
            "id": item["id"],
            "section": item["section"],
            "label": item["label"],
            "status": item["status"],
            "rel_path": item["rel_path"],
            "impact": item["impact"],
            "suggestion": item["suggestion"],
        }
        for item in all_items
        if item["status"] in ("missing", "corrupted", "incompatible")
    ]
    unknown_list = [
        {
            "id": item["id"],
            "section": item["section"],
            "label": item["label"],
            "status": item["status"],
            "rel_path": item["rel_path"],
            "reason": item.get("details", {}).get("reason") or item.get("details", {}).get("probe_reason", "unknown"),
            "impact": item["impact"],
            "suggestion": item["suggestion"],
        }
        for item in all_items
        if item["status"] == "unknown"
    ]

    impacts = [item["impact"] for item in all_items if item["impact"]]
    suggestions = list(dict.fromkeys(item["suggestion"] for item in all_items if item["suggestion"]))

    return {
        "schema": SCHEMA,
        "version": SCHEMA_VERSION,
        "target": {
            "name": root_label,
            "accessible": root_accessible,
            "path_redacted": True,
        },
        "summary": {
            "core_ready": core_ready,
            "status": overall_status,
            "verify_hashes": verify_hashes,
            "runtime_probed": probe_runtime,
            "external_probed": probe_external,
            "counts": {
                "core_required": _section_counts(core_items),
                "optional_features": _section_counts(optional_items),
                "models": _section_counts(model_items),
                "external_tools": _section_counts(external_items),
            },
        },
        "core_required": core_items,
        "optional_features": optional_items,
        "models": model_items,
        "external_tools": external_items,
        "capabilities": capabilities,
        "missing": missing_list,
        "unknown": unknown_list,
        "impacts": impacts,
        "suggestions": suggestions,
    }


def _cap_status(statuses: list[str]) -> str:
    if any(s in ("missing", "corrupted", "incompatible") for s in statuses):
        return "unavailable"
    if any(s == "unknown" for s in statuses):
        return "unknown"
    if all(s == "ok" for s in statuses):
        return "ready"
    return "unknown"


def _build_capabilities(
    *,
    root_accessible: bool,
    by_id: dict[str, dict[str, Any]],
    model_items: list[dict[str, Any]],
    external_items: list[dict[str, Any]],
    onnx_providers: list[str] | None,
    libass_ready: bool | None,
    fonts_ready: bool | None,
) -> list[dict[str, Any]]:
    def _st(item_id: str) -> str:
        item = by_id.get(item_id)
        return item["status"] if item else "missing"

    if not root_accessible:
        return [
            {
                "id": "core_workstation",
                "label": "基础工作站（桌面界面与工程管理）",
                "status": "unknown" if _st("workstation_root") == "unknown" else "unavailable",
                "available": False,
                "notes": "目标工作站目录不可访问。",
            }
        ]

    caps: list[dict[str, Any]] = []

    # 1. Core GUI & workflow
    gui_st = _cap_status([_st("key_files"), _st("portable_python"), _st("qt_plugins"), _st("core_vendor_libs")])
    caps.append(
        {
            "id": "core_workstation_gui",
            "label": "歌紡ぎ桌面工作站（GUI）",
            "status": gui_st,
            "available": gui_st == "ready",
            "notes": "无需 GPU、Adobe 或 N3 即可运行基础流程。" if gui_st == "ready" else "缺少基础运行时或界面插件。",
        }
    )

    # 2. Lyric proofing & ASS subtitle generation
    lyr_st = _cap_status([_st("key_files"), _st("portable_python"), _st("core_vendor_libs")])
    caps.append(
        {
            "id": "lyric_proofing_and_ass",
            "label": "歌词读音校对、注音与 ASS 导出",
            "status": lyr_st,
            "available": lyr_st == "ready",
            "notes": (
                "字体未完全确认，建议检查本机日语字体。"
                if lyr_st == "ready" and fonts_ready is not True
                else "离线假名/罗马音与 ASS 生成就绪。"
                if lyr_st == "ready"
                else "核心脚本或文本依赖缺失。"
            ),
        }
    )

    # 3. FFmpeg video/audio rendering & subtitle pixel check
    ff_st = _cap_status([_st("key_files"), _st("portable_python"), _st("ffmpeg_libass")])
    if ff_st == "ready" and fonts_ready is False:
        ff_cap_st = "degraded"
        ff_notes = "FFmpeg 与 libass 就绪，但未检测到常用日语字体，渲染可能回退默认字体。"
    elif ff_st == "ready":
        ff_cap_st = "ready"
        ff_notes = "内置 FFmpeg 与 libass 就绪。" if libass_ready is not False else "内置 FFmpeg 可用。"
    else:
        ff_cap_st = ff_st
        ff_notes = "缺少便携 FFmpeg 或 libass 支持。"
    caps.append(
        {
            "id": "ffmpeg_ass_render",
            "label": "内置 FFmpeg 音视频处理与 ASS 字幕烧录",
            "status": ff_cap_st,
            "available": ff_cap_st in ("ready", "degraded"),
            "notes": ff_notes,
        }
    )

    # 4. Vocal separation (MDX)
    mdx_models = [m["status"] for m in model_items if m["details"].get("capability") == "vocal_separation"]
    sep_st = _cap_status([_st("key_files"), _st("portable_python"), _st("onnx_audio_runtime"), *mdx_models])
    has_gpu = _st("gpu_acceleration") == "ok"
    caps.append(
        {
            "id": "vocal_separation",
            "label": "本地人声/伴奏分离 (UVR MDX)",
            "status": sep_st,
            "available": sep_st == "ready",
            "notes": (
                f"就绪（{'GPU 加速' if has_gpu else 'CPU 模式'}）。"
                if sep_st == "ready"
                else "可选功能未就绪（缺少基础运行时、ONNX Runtime 或分离模型）；可改用外部现成伴奏。"
            ),
        }
    )

    # 5. Chorus / Dereverb
    ch_models = [m["status"] for m in model_items if m["details"].get("capability") == "chorus_and_dereverb"]
    ch_st = _cap_status([_st("key_files"), _st("portable_python"), _st("onnx_audio_runtime"), *ch_models])
    caps.append(
        {
            "id": "chorus_and_dereverb",
            "label": "和声分离与人声去混响",
            "status": ch_st,
            "available": ch_st == "ready",
            "notes": (
                f"可选模型就绪（{'GPU 加速' if has_gpu else 'CPU 模式'}）。"
                if ch_st == "ready"
                else "可选功能，缺少和声或去混响模型不影响基础流程。"
            ),
        }
    )

    # 6. Listening proof (kaiwa-kana-ctc)
    ctc_models = [m["status"] for m in model_items if m["details"].get("capability") == "listening_proof_ctc"]
    ctc_st = _cap_status([_st("key_files"), _st("portable_python"), _st("onnx_audio_runtime"), *ctc_models])
    caps.append(
        {
            "id": "listening_proof_ctc",
            "label": "本地听音核对 (kaiwa-kana-ctc)",
            "status": ctc_st,
            "available": ctc_st == "ready",
            "notes": (
                f"可选听音模型就绪（{'GPU 加速' if has_gpu else 'CPU 模式'}）。"
                if ctc_st == "ready"
                else "可选功能未就绪；仍可人工或使用词典校对读音。"
            ),
        }
    )

    # 7. MAD vision analysis
    mad_models = [m["status"] for m in model_items if m["details"].get("capability") == "mad_vision_analysis"]
    mad_st = _cap_status([_st("key_files"), _st("portable_python"), _st("onnx_audio_runtime"), *mad_models])
    caps.append(
        {
            "id": "mad_vision_analysis",
            "label": "MAD 画面语义/人脸/字幕检测",
            "status": mad_st,
            "available": mad_st == "ready",
            "notes": (
                f"可选视觉模型全部就绪（{'GPU 加速' if has_gpu else 'CPU 模式'}）。"
                if mad_st == "ready"
                else "可选视觉模型未全部就绪；已有背景视频或手动选片流程不受影响。"
            ),
        }
    )

    # 8. GPU acceleration
    gpu_st = _st("gpu_acceleration")
    ort_ok = _st("onnx_audio_runtime") == "ok"
    caps.append(
        {
            "id": "gpu_acceleration",
            "label": "GPU 推理加速 (DirectML / CUDA)",
            "status": "ready" if gpu_st == "ok" else ("unknown" if gpu_st == "unknown" else "unavailable"),
            "available": gpu_st == "ok",
            "notes": (
                "已启用 GPU 加速。"
                if gpu_st == "ok"
                else (
                    "当前为 CPU 模式，不影响任何基础功能。"
                    if ort_ok
                    else "GPU 加速与本地 ONNX 运行时均未启用，不影响基础歌词/字幕与视频导出流程。"
                )
            ),
        }
    )

    # 9. External tools handoff
    ext_found = [item["label"] for item in external_items if item["status"] == "ok"]
    ext_checked = any(item["status"] != "not_checked" for item in external_items)
    caps.append(
        {
            "id": "external_tools_handoff",
            "label": "外部工具联动（N3 / Adobe / DaVinci 等）",
            "status": "ready" if ext_found else ("unknown" if not ext_checked else "unavailable"),
            "available": bool(ext_found),
            "notes": (
                f"已检测到可选工具：{', '.join(ext_found)}。"
                if ext_found
                else ("已跳过外部软件探测。" if not ext_checked else "未检测到可选外部软件，完全不影响基础独立工作流。")
            ),
        }
    )

    return caps


def _write_new_json(path: Path, payload: dict[str, Any]) -> None:
    """Write UTF-8 JSON to a brand new file only; refuse overwriting existing files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="portable_check",
        description="对任意指定歌紡ぎ便携工作站目录执行只读自检（不改 PATH/注册表/配置，不下载模型，不启动外部软件）。",
    )
    parser.add_argument(
        "root_dir",
        nargs="?",
        default=str(Path(__file__).resolve().parent),
        help="要检查的便携工作站根目录（默认：当前脚本所在目录）。",
    )
    parser.add_argument(
        "--verify-hashes",
        action="store_true",
        help="对已存在的模型文件计算 SHA-256 并与已知校验值比对（默认只检查存在性与文件大小）。",
    )
    parser.add_argument(
        "--no-runtime-probe",
        action="store_true",
        help="跳过便携 Python 与 FFmpeg 子进程探测，仅执行静态文件检查。",
    )
    parser.add_argument(
        "--no-external-probe",
        action="store_true",
        help="跳过可选外部软件（N3/Adobe/DaVinci 等）存在性检查。",
    )
    parser.add_argument(
        "--fail-on-core",
        action="store_true",
        help="当基础必需项未全部就绪（core_ready=false）时返回非零退出码。",
    )
    parser.add_argument(
        "--output",
        default="",
        help="将 JSON 报告写入指定新文件路径（若文件已存在则安全报错退出，绝不覆盖）。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    def _stderr(msg: str) -> None:
        print(f"[portable_check] {msg}", file=sys.stderr)

    output_path = Path(args.output) if args.output else None
    if output_path is not None and output_path.exists():
        err = {
            "ok": False,
            "error": "output_already_exists",
            "message": "目标输出文件已存在，为防止覆盖已安全中止。",
        }
        print(f"[portable_check] 错误：目标输出文件已存在，拒绝覆盖。", file=sys.stderr)
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 2

    root = Path(args.root_dir)
    report = check_portable(
        root,
        verify_hashes=bool(args.verify_hashes),
        probe_runtime=not bool(args.no_runtime_probe),
        probe_external=not bool(args.no_external_probe),
        progress=_stderr,
    )

    if output_path is not None:
        try:
            _write_new_json(output_path, report)
        except FileExistsError:
            err = {
                "ok": False,
                "error": "output_already_exists",
                "message": "目标输出文件已存在，为防止覆盖已安全中止。",
            }
            print("[portable_check] 错误：目标输出文件已存在，拒绝覆盖。", file=sys.stderr)
            print(json.dumps(err, ensure_ascii=False, indent=2))
            return 2
        except OSError as exc:
            err = {
                "ok": False,
                "error": "output_write_failed",
                "message": f"写入输出文件失败: {type(exc).__name__}",
            }
            print(f"[portable_check] 错误：写入输出文件失败 ({type(exc).__name__})。", file=sys.stderr)
            print(json.dumps(err, ensure_ascii=False, indent=2))
            return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))

    if not report["target"]["accessible"]:
        return 2
    if args.fail_on_core and not report["summary"]["core_ready"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
