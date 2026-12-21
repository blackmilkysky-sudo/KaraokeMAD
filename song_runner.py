"""Resumable single-song full-pipeline workflow runner for Utatsumugi (歌紡ぎ) (Task K · song_runner).

Capabilities:
- ``discover``: read-only bare song folder scanner that classifies original audio,
  stems (instrumental/vocals/chorus), timed vs plain lyrics, NicoKara template,
  background video, MAD project/source episodes, and reference photos into a
  ``ProjectContext.to_dict()``-compatible manifest (zero disk writes unless ``--output``).
- ``plan`` (default): strictly read-only dry plan accepting either a manifest JSON
  OR a bare song folder; lists reused files, planned steps, missing inputs with
  ready-to-run commands, and projected outputs (zero disk writes).
- ``run``: executes ready steps into a caller-specified NEW empty working directory
  and saves full provenance/fingerprints into ``runner_state.json``.
- ``resume``: inspects ``runner_state.json``, detects input fingerprint changes,
  missing artifacts, or failed/paused steps, recomputes ONLY affected steps into
  brand-new versioned paths (``r001``, ``r002``, ...), and NEVER overwrites inputs
  or prior outputs.

Full-pipeline opt-in switches (also bundled via ``--full-auto``):
- ``auto_separate`` (``off`` | ``chorus`` | ``both``): run ``separate`` / ``backing_vocals``
  only when target stems are missing (never re-separates existing stems).
- ``auto_timing``: run ``auto_timing.auto_align_ctc`` only when ``timed_lrc`` is missing
  (never replaces existing human timed LRC).
- ``lexicon``: run read-only ``reading_lexicon`` proofreading report.
- ``style_preset``: load & validate a v1 ``style_presets`` JSON cleanly.
- ``export_ae_jsx``: export 60fps ES3 ``ae_lyrics`` ``.jsx`` (marked ``verified_in_ae=False``).
- ``render_mad``: render ``mad/render.py`` background MP4 only when background is missing.
- ``qc_gates`` or ``strict_qc``: run ``subtitle_pixels``, ``audio_drift``, and
  ``transition_qc`` gates after generation; when ``strict_qc=True``, blocking QC findings
  pause ``delivery`` at ``awaiting_confirmation`` for human review.

Safety rules:
- Default stops at subtitles, projects, and QC reports. Calls ``delivery`` ONLY when
  caller explicitly passes ``deliver_enabled=True``, explicit ``versions``, and a usable
  background video. Never launches Adobe or modifies source materials.
"""
from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from atomic_files import write_json_atomic
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import delivery
import karaoke

STATE_SCHEMA = "utatsumugi.song_runner.v1"
STATE_FILENAME = "runner_state.json"
# Bump when rendered pixels change without a corresponding style change.
_NICO_RENDER_REVISION = 2  # exclusive slot windows and hollow cue fallback

_AUDIO_EXTS = frozenset({".flac", ".wav", ".mp3", ".m4a", ".ogg", ".aac", ".opus", ".wma"})
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
_LYRIC_EXTS = frozenset({".lrc", ".txt", ".srt", ".vtt"})
_SKIP_DIR_PREFIXES = (".", "__pycache__", "adobe ", "exports", "backup")

_INST_HINT_RE = re.compile(r"(?:off[\s_\-]?vocal|instrumental|\binst\b|カラオケ|伴奏|纯伴奏|無演唱)", re.IGNORECASE)
_VOCAL_HINT_RE = re.compile(r"(?:\bvocals?\b|lead[\s_\-]?vocal|人声|主唱)", re.IGNORECASE)
_CHORUS_HINT_RE = re.compile(r"(?:chorus|backing[\s_\-]?vocal|和声|留和声|合声)", re.IGNORECASE)
_ON_VOCAL_VIDEO_RE = re.compile(r"(?:on[\s_\-]?vocal|off[\s_\-]?vocal|backing[\s_\-]?vocal)", re.IGNORECASE)
_EPISODE_VIDEO_RE = re.compile(r"(?:ep|vol|#|第)?\s*\d{1,3}$", re.IGNORECASE)
_BG_VIDEO_HINT_RE = re.compile(r"(?:60fps|bg|background|mad|mv|pv|背景|成片|clean)", re.IGNORECASE)
_AVOID_REF_RE = re.compile(r"(?:other|avoid|exclude|confus|排除|易混|非主角)", re.IGNORECASE)
_LRC_TAG_RE = re.compile(r"[\[<]\d{1,2}:\d{2}[.:]\d{2,3}[\]>]")
_SKIP_TXT_RE = re.compile(r"(?:readme|简介|说明|notes?|changelog|license|log)", re.IGNORECASE)


# --------------------------------------------------------------------------- Fingerprints & Paths
def _resolve_path(raw: Any, base_dir: Path | None) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    p = Path(raw.strip())
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return os.path.abspath(os.path.normpath(str(p)))


def file_fingerprint(path_str: str) -> dict[str, Any]:
    """Compute a fast, deterministic fingerprint (sha256 + size + exists) without modifying file."""
    if not path_str:
        return {"path": "", "exists": False, "size": None, "sha256": ""}
    p = Path(path_str)
    if not p.is_file():
        return {"path": str(p), "exists": False, "size": None, "sha256": ""}
    h = hashlib.sha256()
    size = 0
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return {
        "path": str(p.resolve()),
        "exists": True,
        "size": size,
        "sha256": h.hexdigest(),
    }


def _lyric_fingerprint(path_str: str) -> dict[str, Any]:
    from lyrics import reference_path

    fp=file_fingerprint(path_str)
    if path_str:
        sidecar=reference_path(path_str)
        if sidecar.is_file():
            fp["reference"]=file_fingerprint(str(sidecar))
    return fp


def _params_hash(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _classify_lyric_file(path: Path) -> tuple[str, int]:
    """Return ('word_timed'|'line_timed'|'plain', score) read-only."""
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return "plain", 0
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "plain", 0
    word_timed_lines = 0
    line_timed_lines = 0
    has_ruby = any(ln.startswith("@Ruby") or "[kana:" in ln.lower() for ln in lines)
    for ln in lines:
        if ln.startswith("@"):
            continue
        tags = _LRC_TAG_RE.findall(ln)
        if len(tags) >= 3:
            word_timed_lines += 1
        elif len(tags) >= 1:
            line_timed_lines += 1
    if word_timed_lines >= 2:
        return "word_timed", word_timed_lines * 10 + (50 if has_ruby else 0)
    if line_timed_lines >= 2:
        return "line_timed", line_timed_lines * 2 + (10 if has_ruby else 0)
    return "plain", len(lines)


def _audio_quality_rank(path: Path) -> tuple[int, int]:
    ext_rank = {".flac": 5, ".wav": 4, ".m4a": 3, ".ogg": 2, ".mp3": 2, ".aac": 1, ".opus": 1}.get(
        path.suffix.lower(), 0
    )
    try:
        sz = path.stat().st_size
    except OSError:
        sz = 0
    return (ext_rank, sz)


def _is_reparse_point(path: Path) -> bool:
    """Skip links and Windows directory junctions in batch discovery."""
    try:
        info = path.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        return stat.S_ISLNK(info.st_mode) or bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


def discover_song_folder(
    folder_dir: str | Path, *, max_depth: int = 2, follow_links: bool = True,
    max_lyric_bytes: int | None = None,
) -> dict[str, Any]:
    """Read-only scan of a bare song folder to synthesize a ProjectContext-compatible manifest.

    If an existing ``utatsumugi.project.json`` / ``karaokemad.project.json`` is found at
    the folder root, returns it merged with any newly discovered empty slots without
    modifying the original file on disk.
    """
    root = Path(folder_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"找不到单曲目录：{root}")

    notes: list[str] = []
    ambiguous: list[dict[str, Any]] = []

    # Check existing manifest at folder root first
    existing_manifest_path: Path | None = None
    for cand_name in ("utatsumugi.project.json", "karaokemad.project.json"):
        cp = root / cand_name
        if (follow_links or not _is_reparse_point(cp)) and cp.is_file():
            existing_manifest_path = cp
            break

    base_manifest: dict[str, Any] = {}
    if existing_manifest_path is not None:
        try:
            raw = json.loads(existing_manifest_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                base_manifest = raw
                notes.append(f"已发现既有工程清单：{existing_manifest_path.name}")
        except (OSError, json.JSONDecodeError) as exc:
            notes.append(f"既有工程清单无法解析（{type(exc).__name__}），改由目录扫描识别")

    # Collect files up to max_depth skipping auto-save/cache dirs
    audio_files: list[Path] = []
    video_files: list[Path] = []
    lyric_files: list[Path] = []
    n3_files: list[Path] = []
    mad_proj_files: list[Path] = []
    ref_images: list[Path] = []

    def _walk(cur: Path, depth: int) -> None:
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if not follow_links and _is_reparse_point(entry):
                continue
            low_name = entry.name.lower()
            if entry.is_dir():
                if depth >= max_depth:
                    continue
                if any(low_name.startswith(pref) for pref in _SKIP_DIR_PREFIXES):
                    continue
                _walk(entry, depth + 1)
                continue
            try:
                size = entry.stat().st_size
                if size <= 0:
                    continue
            except OSError:
                continue
            ext = entry.suffix.lower()
            if ext in _AUDIO_EXTS:
                audio_files.append(entry)
            elif ext in _VIDEO_EXTS:
                video_files.append(entry)
            elif ext in _LYRIC_EXTS:
                if ext == ".txt" and _SKIP_TXT_RE.search(entry.stem):
                    continue
                if max_lyric_bytes is not None and size > max_lyric_bytes:
                    notes.append(f"歌词超过扫描大小限制，略过：{entry.name}")
                    continue
                lyric_files.append(entry)
            elif ext == ".n3proj":
                n3_files.append(entry)
            elif low_name == "mad_project.json":
                mad_proj_files.append(entry)
            elif ext in _IMAGE_EXTS and ("ref" in cur.name.lower() or "参考" in cur.name):
                ref_images.append(entry)

    _walk(root, 0)

    # Classify audio files
    inst_cands: list[Path] = []
    voc_cands: list[Path] = []
    chorus_cands: list[Path] = []
    source_cands: list[Path] = []
    for af in audio_files:
        stem = af.stem
        if _CHORUS_HINT_RE.search(stem):
            chorus_cands.append(af)
        elif _INST_HINT_RE.search(stem):
            inst_cands.append(af)
        elif _VOCAL_HINT_RE.search(stem):
            voc_cands.append(af)
        else:
            source_cands.append(af)

    source_cands.sort(key=_audio_quality_rank, reverse=True)
    inst_cands.sort(key=_audio_quality_rank, reverse=True)
    voc_cands.sort(key=_audio_quality_rank, reverse=True)
    chorus_cands.sort(key=_audio_quality_rank, reverse=True)

    if len({p.stem.lower() for p in source_cands}) > 1:
        ambiguous.append(
            {
                "field": "source_audio",
                "selected": str(source_cands[0]),
                "candidates": [str(p) for p in source_cands],
                "reason": "目录中存在多个候选原唱音频，已按无损优先规则暂选首个，建议核对",
            }
        )

    # Classify lyrics
    word_timed: list[tuple[int, Path]] = []
    other_lyrics: list[tuple[int, Path]] = []
    for lf in lyric_files:
        kind, score = _classify_lyric_file(lf)
        if kind == "word_timed":
            word_timed.append((score, lf))
        else:
            other_lyrics.append((score, lf))
    word_timed.sort(key=lambda t: t[0], reverse=True)
    other_lyrics.sort(key=lambda t: t[0], reverse=True)

    if len(word_timed) > 1:
        ambiguous.append(
            {
                "field": "timed_lrc",
                "selected": str(word_timed[0][1]),
                "candidates": [str(p) for _, p in word_timed],
                "reason": "发现多个逐字打轴 LRC，已优先选择含 @Ruby 且行数最多的版本",
            }
        )

    # Identify source clips referenced by an existing mad_project.json so they aren't mistaken for finished background
    mad_source_paths: set[str] = set()
    if mad_proj_files:
        try:
            mp_obj = json.loads(mad_proj_files[0].read_text(encoding="utf-8-sig"))
            raw_vids = (mp_obj.get("media") or {}).get("videos")
            vid_items = raw_vids.values() if isinstance(raw_vids, dict) else (raw_vids if isinstance(raw_vids, list) else ())
            for vinfo in vid_items:
                vp = vinfo.get("path") if isinstance(vinfo, dict) else ""
                if isinstance(vp, str) and vp.strip():
                    mad_source_paths.add(os.path.normcase(os.path.abspath(_resolve_path(vp, mad_proj_files[0].parent))))
        except (OSError, ValueError, AttributeError):
            pass

    # Classify videos: finished background vs episode source clips (skip On/Off Vocal finished renders)
    bg_cands: list[Path] = []
    episode_cands: list[Path] = []
    for vf in video_files:
        if _ON_VOCAL_VIDEO_RE.search(vf.stem):
            continue
        in_subdir = vf.parent != root
        is_mad_src = os.path.normcase(str(vf.resolve())) in mad_source_paths
        if is_mad_src or in_subdir or _EPISODE_VIDEO_RE.search(vf.stem):
            episode_cands.append(vf)
        elif _BG_VIDEO_HINT_RE.search(vf.stem):
            bg_cands.append(vf)
        else:
            bg_cands.append(vf)

    bg_cands.sort(key=lambda p: (1 if _BG_VIDEO_HINT_RE.search(p.stem) else 0, p.stat().st_size), reverse=True)
    episode_cands.sort(key=lambda p: p.name.lower())

    # Classify reference photos if a refs/ subfolder exists
    pos_refs = [str(p) for p in ref_images if not _AVOID_REF_RE.search(p.stem)]
    avoid_refs = [str(p) for p in ref_images if _AVOID_REF_RE.search(p.stem)]

    manifest: dict[str, Any] = {
        "song_title": str(base_manifest.get("song_title") or root.name),
        "source_audio": str(base_manifest.get("source_audio") or (source_cands[0] if source_cands else "")),
        "instrumental_audio": str(base_manifest.get("instrumental_audio") or (inst_cands[0] if inst_cands else "")),
        "vocals_audio": str(base_manifest.get("vocals_audio") or (voc_cands[0] if voc_cands else "")),
        "chorus_audio": str(base_manifest.get("chorus_audio") or (chorus_cands[0] if chorus_cands else "")),
        "lyrics_file": str(
            base_manifest.get("lyrics_file")
            or (other_lyrics[0][1] if other_lyrics else (word_timed[0][1] if word_timed else ""))
        ),
        "timed_lrc": str(base_manifest.get("timed_lrc") or (word_timed[0][1] if word_timed else "")),
        "nicokara_project": str(base_manifest.get("nicokara_project") or (n3_files[0] if n3_files else "")),
        "mad_project_file": str(base_manifest.get("mad_project_file") or (mad_proj_files[0] if mad_proj_files else "")),
        "mad_videos": list(base_manifest.get("mad_videos") or [str(p) for p in episode_cands]),
        "exports": dict(base_manifest.get("exports") or {}),
        "extras": copy.deepcopy(base_manifest.get("extras") or {}),
    }
    if not manifest["exports"].get("mad_video") and bg_cands:
        manifest["exports"]["mad_video"] = str(bg_cands[0])
    if pos_refs and "references" not in manifest["extras"]:
        manifest["extras"]["references"] = pos_refs
    if avoid_refs and "avoid_references" not in manifest["extras"]:
        manifest["extras"]["avoid_references"] = avoid_refs

    return {
        "schema": "utatsumugi.song_discovery.v1",
        "folder": str(root),
        "existing_manifest": str(existing_manifest_path) if existing_manifest_path else "",
        "manifest": manifest,
        "candidates": {
            "source_audio": [str(p) for p in source_cands],
            "instrumental_audio": [str(p) for p in inst_cands],
            "vocals_audio": [str(p) for p in voc_cands],
            "chorus_audio": [str(p) for p in chorus_cands],
            "timed_lrc": [str(p) for _, p in word_timed],
            "lyrics_file": [str(p) for _, p in other_lyrics],
            "background_video": [str(p) for p in bg_cands],
            "mad_videos": [str(p) for p in episode_cands],
            "mad_project_file": [str(p) for p in mad_proj_files],
            "nicokara_project": [str(p) for p in n3_files],
            "references": pos_refs,
            "avoid_references": avoid_refs,
        },
        "ambiguous": ambiguous,
        "notes": notes,
    }


def _load_manifest(
    manifest: dict[str, Any] | str | Path,
    base_dir: str | Path | None = None,
) -> tuple[dict[str, Any], str, Path]:
    if isinstance(manifest, dict):
        bdir = Path(base_dir).resolve() if base_dir else Path.cwd().resolve()
        return copy.deepcopy(manifest), "", bdir
    mpath = Path(manifest).resolve()
    if mpath.is_dir():
        disc = discover_song_folder(mpath)
        bdir = Path(base_dir).resolve() if base_dir else mpath
        return disc["manifest"], disc["existing_manifest"] or "", bdir
    if not mpath.is_file():
        raise FileNotFoundError(f"找不到单曲清单文件或目录：{mpath}")
    data = json.loads(mpath.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("单曲清单 JSON 格式无效。")
    bdir = Path(base_dir).resolve() if base_dir else mpath.parent
    return data, str(mpath), bdir


def _extract_ass_style(
    manifest: dict[str, Any],
    overrides: dict[str, Any] | None = None,
    preset_style: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extras = manifest.get("extras") if isinstance(manifest.get("extras"), dict) else {}
    saved = extras.get("ass_style") if isinstance(extras.get("ass_style"), dict) else {}
    merged_src = dict(saved)
    if preset_style:
        merged_src.update(preset_style)
    style = {
        "font": str(merged_src.get("font") or karaoke.Style.font),
        "size": int(merged_src.get("size") or karaoke.Style.size),
        "outline": int(merged_src.get("outline") if merged_src.get("outline") is not None else karaoke.Style.outline),
        "before": str(merged_src.get("before") or karaoke.Style.before),
        "after": str(merged_src.get("after") or karaoke.Style.after),
        "edge": str(merged_src.get("edge") or karaoke.Style.edge),
        "fit": bool(merged_src.get("fit", karaoke.Style.fit)),
        "reading": str(merged_src.get("reading") or karaoke.Style.reading),
    }
    if overrides:
        for k, v in overrides.items():
            if v is not None and k in style:
                style[k] = v
    return style


def _extract_nico_config(manifest: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    """Match Step 5/7's full project settings, not the flattened ASS export."""
    import n3_model

    extras = manifest.get("extras") if isinstance(manifest.get("extras"), dict) else {}
    saved = extras.get("nicokara_studio")
    if isinstance(saved, dict):
        cfg = n3_model.NicoKaraConfig.from_dict(saved)
    else:
        cfg = n3_model.default_config()
        if isinstance(extras.get("ass_style"), dict) and extras["ass_style"]:
            # Mirror the editor for older projects. Explicit runner ASS flags
            # remain confined to ASS/AE and cannot flatten the native gradients.
            n3_model.apply_karaoke_style(cfg, karaoke.Style(**_extract_ass_style(manifest)))
    cue_font = _resolve_path(manifest.get("cue_font_file") or cfg.cue_font_file, base_dir)
    if cue_font and not Path(cue_font).is_file():
        raise ValueError("保存的 Nico 提示点字体已不存在，请在第 5 步重新选择字体。")
    cfg.cue_font_file = cue_font
    return cfg.to_dict()


def _require_subtitle_engine(engine: str) -> None:
    if engine not in ("ass", "nico"):
        raise ValueError(f"不支持的字幕交付引擎：{engine!r}（可选 ass / nico）")


def _load_style_preset(preset_path: str | Path | None) -> tuple[dict[str, Any] | None, list[dict[str, str]] | None, str]:
    if not preset_path:
        return None, None, ""
    import style_presets

    p = Path(preset_path).resolve()
    loaded = style_presets.load_preset_file(p)
    return dict(loaded["style"]), loaded.get("singer_roles"), str(p)


def _discover_inputs(
    manifest: dict[str, Any],
    base_dir: Path,
    *,
    materials_plan: str | Path | None = None,
    background: str | Path | None = None,
    singer_roles_override: dict[str, Any] | None = None,
    lexicon: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only extraction of existing reusable assets and missing prerequisites."""
    def _existing(raw: Any) -> str:
        rp = _resolve_path(raw, base_dir)
        return rp if (rp and Path(rp).is_file()) else ""

    source_audio = _existing(manifest.get("source_audio"))
    instrumental_audio = _existing(manifest.get("instrumental_audio"))
    vocals_audio = _existing(manifest.get("vocals_audio"))
    chorus_audio = _existing(manifest.get("chorus_audio"))
    lyrics_file = _existing(manifest.get("lyrics_file"))
    timed_lrc = _existing(manifest.get("timed_lrc"))
    mad_project_file = _existing(manifest.get("mad_project_file"))

    exports = manifest.get("exports") if isinstance(manifest.get("exports"), dict) else {}
    bg_video = ""
    if background:
        bg_video = _existing(str(background))
    if not bg_video:
        bg_video = _existing(exports.get("mad_video"))
    if not bg_video and not mad_project_file and isinstance(manifest.get("mad_videos"), list):
        for v in manifest["mad_videos"]:
            hit = _existing(v)
            if hit:
                bg_video = hit
                break

    mat_plan_path = _existing(str(materials_plan)) if materials_plan else ""
    lexicon_path = _existing(str(lexicon)) if lexicon else ""
    extras = manifest.get("extras") if isinstance(manifest.get("extras"), dict) else {}
    singer_roles = singer_roles_override if singer_roles_override is not None else extras.get("singer_roles")
    if singer_roles is not None and not isinstance(singer_roles, dict):
        singer_roles = None
    if singer_roles and singer_roles.get("assignments") and singer_roles.get("signature"):
        import lyrics as lyrics_mod
        source = timed_lrc or lyrics_file
        if not source:
            raise ValueError("声部分配缺少对应歌词，请在第五步重新确认")
        lines, _ = karaoke.parse_lrc(lyrics_mod.read_text(source)[0])
        signature = hashlib.sha256(repr([(l.number, l.text) for l in lines]).encode("utf8")).hexdigest()
        if signature != singer_roles["signature"]:
            raise ValueError("歌词或行号已变化，请在第五步重新确认声部分配后新建任务")

    return {
        "song_title": str(manifest.get("song_title") or base_dir.name or "未命名单曲"),
        "source_audio": source_audio,
        "instrumental_audio": instrumental_audio,
        "vocals_audio": vocals_audio,
        "chorus_audio": chorus_audio,
        "lyrics_file": lyrics_file,
        "timed_lrc": timed_lrc,
        "mad_project_file": mad_project_file,
        "background_video": bg_video,
        "materials_plan": mat_plan_path,
        "lexicon": lexicon_path,
        "singer_roles": singer_roles,
    }


def _build_review_gui_commands(
    *,
    lyrics_path: str = "",
    timed_lrc: str = "",
    audio_path: str = "",
    vocals_path: str = "",
) -> dict[str, str]:
    aud_flag = f' --vocals "{vocals_path}"' if vocals_path else (f' --audio "{audio_path}"' if audio_path else "")
    lyr_target = lyrics_path or timed_lrc
    tm_target = timed_lrc or lyrics_path
    cmds: dict[str, str] = {}
    if lyr_target:
        cmds["lyrics_review_gui"] = f'.\\runtime\\python.exe -X utf8 qt_ui\\shell.py --step lyrics --lyrics "{lyr_target}"{aud_flag}'
    if tm_target:
        cmds["timing_review_gui"] = f'.\\runtime\\python.exe -X utf8 qt_ui\\shell.py --step timing --timed-lrc "{tm_target}"{aud_flag}'
    return cmds


def _suggested_commands(inputs: dict[str, Any]) -> dict[str, str]:
    cmds: dict[str, str] = {}
    if not inputs["timed_lrc"]:
        lyr = inputs["lyrics_file"] or "<歌词.lrc>"
        voc = inputs["vocals_audio"] or inputs["source_audio"] or "<vocals.wav>"
        cmds["auto_timing"] = f'.\\runtime\\python.exe -X utf8 auto_timing.py align "{lyr}" "{voc}" --output "初稿.lrc"'
    if not inputs["instrumental_audio"] and inputs["source_audio"]:
        cmds["separate"] = f'.\\runtime\\python.exe -X utf8 separate.py "{inputs["source_audio"]}" "分离输出" --backend auto'
    if not inputs["chorus_audio"] and inputs["source_audio"]:
        cmds["backing_vocals"] = f'.\\runtime\\python.exe -X utf8 backing_vocals.py "{inputs["source_audio"]}" "留和声输出" --backend auto --dereverb'
    if not inputs["mad_project_file"] and not inputs["materials_plan"]:
        cmds["mad_materials"] = '.\\runtime\\python.exe -X utf8 mad\\agent_cli.py materials "<素材目录>" --output "materials.json"'
    cmds.update(
        _build_review_gui_commands(
            lyrics_path=inputs.get("lyrics_file", ""),
            timed_lrc=inputs.get("timed_lrc", ""),
            audio_path=inputs.get("source_audio", ""),
            vocals_path=inputs.get("vocals_audio", ""),
        )
    )
    return cmds


def _validate_pipeline_options(
    *,
    auto_separate: str,
    audio_backend: str,
    render_fps: int,
    fmt: str,
    versions: list[str],
) -> None:
    if auto_separate not in ("", "off", "chorus", "both"):
        raise ValueError(f"不支持的自动分离模式：{auto_separate!r}（可选 off / chorus / both）")
    if audio_backend not in ("auto", "cuda", "directml", "cpu"):
        raise ValueError(f"不支持的音频推理后端：{audio_backend!r}（可选 auto / cuda / directml / cpu）")
    if render_fps not in (24, 30, 60):
        raise ValueError(f"不支持的 MAD 渲染帧率：{render_fps}（可选 24 / 30 / 60）")
    invalid_versions = [v for v in versions if v not in delivery.VERSIONS]
    if invalid_versions:
        raise ValueError(f"不支持的交付版本：{', '.join(invalid_versions)}（可选 on / off / chorus）")
    if fmt not in ("mkv", "mp4"):
        raise ValueError(f"不支持的交付封装格式：{fmt!r}（可选 mkv / mp4）")


# --------------------------------------------------------------------------- Plan (Zero Side Effects)
def plan_song(
    manifest: dict[str, Any] | str | Path,
    *,
    base_dir: str | Path | None = None,
    work_dir: str | Path | None = None,
    materials_plan: str | Path | None = None,
    background: str | Path | None = None,
    ass_style: dict[str, Any] | None = None,
    style_preset: str | Path | None = None,
    singer_roles: dict[str, Any] | None = None,
    lexicon: str | Path | None = None,
    auto_separate: str = "",
    audio_backend: str = "auto",
    auto_timing: bool = False,
    export_ae_jsx: bool = False,
    render_mad: bool = False,
    render_fps: int = 60,
    qc_gates: bool = False,
    strict_qc: bool = False,
    qc_max_samples: int = 16,
    require_review: bool = False,
    deliver_enabled: bool = False,
    versions: list[str] | None = None,
    fmt: str = "mkv",
    subtitle_engine: str = "ass",
    export_n3proj: bool = False,
    open_in: str = "",
) -> dict[str, Any]:
    """Build a strictly read-only execution plan for a single-song manifest or bare folder (zero disk writes)."""
    data, mpath, bdir = _load_manifest(manifest, base_dir=base_dir)
    preset_style, _preset_roles, preset_resolved = _load_style_preset(style_preset)
    inputs = _discover_inputs(
        data,
        bdir,
        materials_plan=materials_plan,
        background=background,
        singer_roles_override=singer_roles,
        lexicon=lexicon,
    )
    style = _extract_ass_style(data, overrides=ass_style, preset_style=preset_style)
    _require_subtitle_engine(subtitle_engine)
    qc_gates = qc_gates or strict_qc
    needs_nico = export_n3proj or ((deliver_enabled or qc_gates) and subtitle_engine == "nico")
    nico_config = _extract_nico_config(data, bdir) if needs_nico else None
    cmds = _suggested_commands(inputs)
    wdir = Path(work_dir).resolve() if work_dir else None

    req_versions = [v.strip() for v in (versions or []) if v and v.strip()]
    _validate_pipeline_options(
        auto_separate=auto_separate,
        audio_backend=audio_backend,
        render_fps=render_fps,
        fmt=fmt,
        versions=req_versions,
    )

    reused_files: dict[str, str] = {
        k: v
        for k, v in inputs.items()
        if k not in ("song_title", "singer_roles") and isinstance(v, str) and v
    }
    if preset_resolved:
        reused_files["style_preset"] = preset_resolved
    missing_inputs: list[dict[str, str]] = []
    steps: list[dict[str, Any]] = []

    # Optional Upstream Step A: Audio separation (opt-in only; never re-separates existing stems)
    will_have_inst = bool(inputs["instrumental_audio"])
    will_have_vocals = bool(inputs["vocals_audio"])
    will_have_chorus = bool(inputs["chorus_audio"])
    if auto_separate:
        need_off = auto_separate in ("off", "both") and not will_have_inst
        need_chorus = auto_separate in ("chorus", "both") and not will_have_chorus
        if not need_off and not need_chorus:
            steps.append(
                {
                    "id": "audio_separate",
                    "action": "reuse",
                    "reason": "所需伴奏/和声音轨均已存在，复用已有文件，绝不重复分离",
                    "planned_output": inputs["chorus_audio"] or inputs["instrumental_audio"],
                }
            )
        elif not inputs["source_audio"]:
            missing_inputs.append(
                {"field": "source_audio", "reason": "启用自动分离但缺少原唱音频 source_audio", "suggested_command": ""}
            )
            steps.append(
                {
                    "id": "audio_separate",
                    "action": "awaiting_confirmation",
                    "reason": "缺少原唱音频 source_audio，无法执行音频分离",
                    "planned_output": "",
                }
            )
        else:
            sep_dir = str((wdir / "audio" / "r001").resolve()) if wdir else "audio/r001"
            mode_lbl = "留和声双段分离 (backing_vocals)" if need_chorus else "普通分离 (separate)"
            steps.append(
                {
                    "id": "audio_separate",
                    "action": "run",
                    "reason": f"显式启用自动分离：{mode_lbl}（后端 {audio_backend}）",
                    "inputs": {"source_audio": inputs["source_audio"], "existing_vocals": inputs["vocals_audio"]},
                    "planned_output": sep_dir,
                }
            )
            if need_off or need_chorus:
                will_have_inst = True
                will_have_vocals = True
            if need_chorus:
                will_have_chorus = True

    # Optional Upstream Step B: Reading lexicon proofreading (read-only)
    if inputs["lexicon"] and (inputs["timed_lrc"] or inputs["lyrics_file"]):
        lex_out = str((wdir / "qc" / "reading_lexicon_r001.json").resolve()) if wdir else "qc/reading_lexicon_r001.json"
        steps.append(
            {
                "id": "reading_lexicon",
                "action": "run",
                "reason": "只读运行个人读音词典校对（绝不写回原 LRC）",
                "inputs": {"lexicon": inputs["lexicon"], "lyrics": inputs["timed_lrc"] or inputs["lyrics_file"]},
                "planned_output": lex_out,
            }
        )

    # Optional Upstream Step C: CTC Auto-Timing (opt-in only when timed_lrc is missing)
    will_have_timed_lrc = bool(inputs["timed_lrc"])
    if auto_timing:
        if will_have_timed_lrc:
            steps.append(
                {
                    "id": "auto_timing",
                    "action": "reuse",
                    "reason": "已有逐字时间轴 timed_lrc，优先保留人工打轴，跳过 CTC 自动打轴",
                    "planned_output": inputs["timed_lrc"],
                }
            )
        elif inputs["lyrics_file"] and (will_have_vocals or inputs["source_audio"]):
            draft_lrc = str((wdir / "timing" / "draft_r001.lrc").resolve()) if wdir else "timing/draft_r001.lrc"
            steps.append(
                {
                    "id": "auto_timing",
                    "action": "run",
                    "reason": "显式启用 CTC 自动打轴初稿（附带 TimingReview 疑点检查报告）",
                    "inputs": {
                        "lyrics_file": inputs["lyrics_file"],
                        "audio": inputs["vocals_audio"] or inputs["source_audio"] or "audio/r001/vocals.wav",
                    },
                    "planned_output": draft_lrc,
                }
            )
            will_have_timed_lrc = True
        else:
            missing_inputs.append(
                {
                    "field": "lyrics_file / audio",
                    "reason": "启用自动打轴但缺少歌词文件或可用人声/原唱音频",
                    "suggested_command": cmds.get("auto_timing", ""),
                }
            )
            steps.append(
                {
                    "id": "auto_timing",
                    "action": "awaiting_confirmation",
                    "reason": "缺少歌词或音频，无法运行 CTC 自动打轴",
                    "suggested_command": cmds.get("auto_timing", ""),
                    "planned_output": "",
                }
            )

    # Step 1: ASS generation
    needs_review_gate = bool(require_review and auto_timing and not inputs["timed_lrc"] and will_have_timed_lrc)
    if needs_review_gate:
        gui_cmds = _build_review_gui_commands(
            lyrics_path=inputs["lyrics_file"],
            timed_lrc=(str((wdir / "timing" / "draft_r001.lrc").resolve()) if wdir else "timing/draft_r001.lrc"),
            audio_path=inputs["source_audio"],
            vocals_path=inputs["vocals_audio"],
        )
        steps.append(
            {
                "id": "human_review",
                "action": "awaiting_confirmation",
                "reason": "自动打轴初稿生成后将强制暂停，等待询问用户是否打开可视窗口手动核对注音与打轴（确认后 resume --confirm-review 继续）",
                "gui_commands": gui_cmds,
                "planned_output": "",
            }
        )
    if will_have_timed_lrc:
        ass_out = str((wdir / "ass" / "karaoke_r001.ass").resolve()) if wdir else "ass/karaoke_r001.ass"
        steps.append(
            {
                "id": "ass",
                "action": "run",
                "reason": "复用已有逐字时间轴生成 ASS 字幕" if inputs["timed_lrc"] else "基于自动打轴初稿生成 ASS 字幕",
                "inputs": {"timed_lrc": inputs["timed_lrc"] or "timing/draft_r001.lrc"},
                "planned_output": ass_out,
            }
        )
    else:
        missing_inputs.append(
            {
                "field": "timed_lrc",
                "reason": "缺少逐字打轴 LRC（不会自动替换人工歌词）",
                "suggested_command": cmds.get("auto_timing", ""),
            }
        )
        steps.append(
            {
                "id": "ass",
                "action": "awaiting_confirmation",
                "reason": "缺少逐字时间轴 timed_lrc，停在待确认项；请先人工确认或运行 auto_timing",
                "suggested_command": cmds.get("auto_timing", ""),
                "planned_output": "",
            }
        )

    # Optional Step 1b: AE editable lyrics .jsx export
    if export_ae_jsx:
        if will_have_timed_lrc:
            jsx_out = str((wdir / "ae" / "lyrics_r001.jsx").resolve()) if wdir else "ae/lyrics_r001.jsx"
            steps.append(
                {
                    "id": "ae_lyrics",
                    "action": "run",
                    "reason": "导出 60fps ES3 可编辑 AE 字幕脚本（需后续在真机 AE 验收）",
                    "planned_output": jsx_out,
                }
            )
        else:
            steps.append(
                {
                    "id": "ae_lyrics",
                    "action": "skip",
                    "reason": "缺少逐字时间轴，跳过 AE 字幕脚本导出",
                    "planned_output": "",
                }
            )

    # Step 2: MAD project
    will_have_mad_project = False
    if inputs["mad_project_file"]:
        will_have_mad_project = True
        steps.append(
            {
                "id": "mad_project",
                "action": "reuse",
                "reason": "复用清单中已有的 MAD 工程文件",
                "inputs": {"mad_project_file": inputs["mad_project_file"]},
                "planned_output": inputs["mad_project_file"],
            }
        )
    elif inputs["materials_plan"] and inputs["source_audio"]:
        will_have_mad_project = True
        mad_dir = str((wdir / "mad_r001").resolve()) if wdir else "mad_r001"
        steps.append(
            {
                "id": "mad_project",
                "action": "run",
                "reason": "按显式提供的素材方案生成新 MAD 工程",
                "inputs": {
                    "materials_plan": inputs["materials_plan"],
                    "source_audio": inputs["source_audio"],
                    "lyrics": inputs["timed_lrc"] or inputs["lyrics_file"],
                },
                "planned_output": mad_dir,
            }
        )
    elif inputs["background_video"]:
        steps.append(
            {
                "id": "mad_project",
                "action": "reuse_background",
                "reason": "已有可用背景视频且未要求新建 MAD 工程，直接复用背景",
                "inputs": {"background_video": inputs["background_video"]},
                "planned_output": inputs["background_video"],
            }
        )
    else:
        missing_inputs.append(
            {
                "field": "mad_project_file / background_video",
                "reason": "缺少可用背景视频、已有 MAD 工程或显式素材方案",
                "suggested_command": cmds.get("mad_materials", ""),
            }
        )
        steps.append(
            {
                "id": "mad_project",
                "action": "awaiting_confirmation",
                "reason": "缺少背景视频与素材方案，停在待确认项（不阻塞 ASS 等独立步骤）",
                "suggested_command": cmds.get("mad_materials", ""),
                "planned_output": "",
            }
        )

    # Optional Step 2b: Render MAD background video (opt-in only when no background exists)
    will_have_bg = bool(inputs["background_video"])
    if render_mad:
        if will_have_bg:
            steps.append(
                {
                    "id": "mad_render",
                    "action": "reuse",
                    "reason": "已有可用背景视频，跳过 MAD 背景渲染",
                    "planned_output": inputs["background_video"],
                }
            )
        elif will_have_mad_project:
            bg_out = str((wdir / "mad_render" / "bg_r001.mp4").resolve()) if wdir else "mad_render/bg_r001.mp4"
            steps.append(
                {
                    "id": "mad_render",
                    "action": "run",
                    "reason": f"显式启用 MAD 背景渲染（{render_fps} fps MP4）",
                    "planned_output": bg_out,
                }
            )
            will_have_bg = True
        else:
            steps.append(
                {
                    "id": "mad_render",
                    "action": "awaiting_confirmation",
                    "reason": "缺少 MAD 工程，无法渲染背景视频",
                    "planned_output": "",
                }
            )

    if export_n3proj:
        nico_out = str((wdir / "nico" / "karaoke_r001.n3proj").resolve()) if wdir else "nico/karaoke_r001.n3proj"
        steps.append({
            "id": "nico",
            "action": "run" if will_have_timed_lrc else "awaiting_confirmation",
            "reason": "按第 5 步完整样式新建 NicoKara 工程，无需模板（外部软件仍需复核）" if will_have_timed_lrc
                      else "需要已确认的逐字 LRC，暂不生成 NicoKara 工程",
            "planned_output": nico_out if will_have_timed_lrc else "",
        })

    # Step 3: MAD quality report
    if will_have_mad_project:
        qc_out = str((wdir / "qc" / "quality_r001.json").resolve()) if wdir else "qc/quality_r001.json"
        steps.append(
            {
                "id": "mad_quality",
                "action": "run",
                "reason": "对 MAD 工程执行只读时间线质检并输出报告",
                "planned_output": qc_out,
            }
        )
    else:
        steps.append(
            {
                "id": "mad_quality",
                "action": "skip",
                "reason": "当前流程复用纯背景视频或缺少 MAD 工程，跳过 MAD 质检",
                "planned_output": "",
            }
        )

    # Optional QC Gates (G subtitle_pixels, I audio_drift, F transition_qc)
    if qc_gates:
        if will_have_timed_lrc:
            sp_out = str((wdir / "qc" / "subtitle_pixels_r001.json").resolve()) if wdir else "qc/subtitle_pixels_r001.json"
            steps.append(
                {
                    "id": "qc_subtitle_pixels",
                    "action": "run",
                    "reason": ("Nico 原生" if subtitle_engine == "nico" else "ASS 兼容")
                              + f"字幕像素质检（max_samples={qc_max_samples}）",
                    "planned_output": sp_out,
                }
            )
        if inputs["source_audio"] and (will_have_inst or will_have_chorus):
            dr_out = str((wdir / "qc" / "audio_drift_r001.json").resolve()) if wdir else "qc/audio_drift_r001.json"
            steps.append(
                {
                    "id": "qc_audio_drift",
                    "action": "run",
                    "reason": "整曲多窗口音轨漂移质检（原唱 vs 伴奏/和声）",
                    "planned_output": dr_out,
                }
            )
        if will_have_mad_project and will_have_bg:
            tq_out = str((wdir / "qc" / "transition_qc_r001.json").resolve()) if wdir else "qc/transition_qc_r001.json"
            steps.append(
                {
                    "id": "qc_transitions",
                    "action": "run",
                    "reason": "合成视频切点转场与闪帧质检",
                    "planned_output": tq_out,
                }
            )

    # Step 4: Delivery (explicit opt-in ONLY; default stops at project & reports)
    if not deliver_enabled:
        steps.append(
            {
                "id": "delivery",
                "action": "skip",
                "reason": "默认停在工程与质检报告阶段（未启用 --deliver 显式成片开关）",
                "planned_output": "",
            }
        )
    else:
        track_avail = {
            "on": bool(inputs["source_audio"]),
            "off": will_have_inst,
            "chorus": will_have_chorus,
        }
        track_map = {
            "on": inputs["source_audio"],
            "off": inputs["instrumental_audio"] or ("audio/r001/instrumental.wav" if will_have_inst else ""),
            "chorus": inputs["chorus_audio"] or ("audio/r001/chorus_instrumental.wav" if will_have_chorus else ""),
        }
        deliv_missing: list[str] = []
        if not req_versions:
            deliv_missing.append("未指定交付版本（--versions on,off,chorus）")
        if not will_have_bg:
            deliv_missing.append("缺少可用背景视频（不会自动调用 Adobe 或渲染整曲 MAD）")
        if subtitle_engine == "nico" and not will_have_timed_lrc:
            deliv_missing.append("内置 Nico 需要逐字时间轴（不会静默退回 ASS 或无字幕）")
        elif strict_qc and not will_have_timed_lrc and (data.get("timed_lrc") or auto_timing):
            deliv_missing.append("严格字幕质检缺少指定的逐字时间轴")
        for v in req_versions:
            if not track_avail.get(v):
                deliv_missing.append(f"缺少 {delivery.VERSIONS[v]} 对应音轨（不会自动重做分离）")
                if v == "off" and cmds.get("separate"):
                    missing_inputs.append({"field": "instrumental_audio", "reason": "缺少伴奏音轨", "suggested_command": cmds["separate"]})
                elif v == "chorus" and cmds.get("backing_vocals"):
                    missing_inputs.append({"field": "chorus_audio", "reason": "缺少和声音轨", "suggested_command": cmds["backing_vocals"]})

        if deliv_missing:
            steps.append(
                {
                    "id": "delivery",
                    "action": "awaiting_confirmation",
                    "reason": "；".join(deliv_missing),
                    "planned_output": "",
                }
            )
        else:
            deliv_dir = str((wdir / "delivery" / "r001").resolve()) if wdir else "delivery/r001"
            gate_note = "（带严格 QC 门禁）" if (qc_gates and strict_qc) else ""
            steps.append(
                {
                    "id": "delivery",
                    "action": "run",
                    "reason": f"显式启用成片交付（{subtitle_engine.upper()} 字幕，格式 {fmt}，版本 {','.join(req_versions)}）{gate_note}",
                    "inputs": {
                        "background_video": inputs["background_video"] or "mad_render/bg_r001.mp4",
                        "tracks": {v: track_map[v] for v in req_versions},
                    },
                    "planned_output": deliv_dir,
                }
            )

    import nle_launcher

    return {
        "mode": "plan",
        "song_title": inputs["song_title"],
        "manifest_path": mpath,
        "base_dir": str(bdir),
        "work_dir": str(wdir) if wdir else "",
        "ass_style": style,
        **({"nico_config": nico_config} if nico_config is not None else {}),
        "pipeline_options": {
            "subtitle_engine": subtitle_engine,
            "export_n3proj": bool(export_n3proj),
            "auto_separate": auto_separate,
            "audio_backend": audio_backend,
            "auto_timing": bool(auto_timing),
            "export_ae_jsx": bool(export_ae_jsx),
            "render_mad": bool(render_mad),
            "render_fps": int(render_fps),
            "qc_gates": bool(qc_gates),
            "strict_qc": bool(strict_qc),
            "qc_max_samples": int(qc_max_samples),
            "require_review": bool(require_review),
            "open_in": str(open_in or ""),
        },
        "local_nle_tools": nle_launcher.available_tools(),
        "reused_files": reused_files,
        "missing_inputs": missing_inputs,
        "suggested_commands": cmds,
        "steps": steps,
    }


# --------------------------------------------------------------------------- Default Step Executors
def _default_exec_separate(
    source_audio: str,
    out_dir: Path,
    *,
    mode: str,
    backend: str,
    existing_vocals: str,
    lyrics_path: str,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    if mode in ("chorus", "both"):
        import backing_vocals as bv

        res = bv.extract_backing_vocals(
            source=source_audio,
            output_dir=out_dir,
            backend=backend,
            existing_vocals=existing_vocals or None,
            dereverb=True,
            lyrics_path=lyrics_path or None,
            bracket_gate=bool(lyrics_path),
            export_au_sesx=False,
            auto_download=False,
            progress=lambda p, m: progress(f"[audio_separate] {p}% {m}"),
        )
        outs = [res["instrumental"], res["chorus_instrumental"]]
        if res.get("lead_vocals"):
            outs.append(res["lead_vocals"])
        if res.get("backing_vocals"):
            outs.append(res["backing_vocals"])
        return {
            "outputs": [str(Path(p).resolve()) for p in outs if p and Path(p).is_file()],
            "instrumental_audio": str(Path(res["instrumental"]).resolve()),
            "vocals_audio": str(Path(res.get("lead_vocals") or existing_vocals or "").resolve())
            if (res.get("lead_vocals") or existing_vocals)
            else "",
            "chorus_audio": str(Path(res["chorus_instrumental"]).resolve()),
            "warnings": [],
        }

    import separate as sep_mod

    inst, voc = sep_mod.separate(
        source_audio,
        out_dir,
        progress=lambda p, m: progress(f"[audio_separate] {p}% {m}"),
        backend=backend,
    )
    return {
        "outputs": [str(inst.resolve()), str(voc.resolve())],
        "instrumental_audio": str(inst.resolve()),
        "vocals_audio": str(voc.resolve()),
        "chorus_audio": "",
        "warnings": [],
    }


def _default_exec_reading_lexicon(lyrics_path: str, lexicon_path: str, out_json: Path) -> dict[str, Any]:
    import lyrics as lyrics_mod
    import reading_lexicon

    text, _ = lyrics_mod.read_draft(lyrics_path)
    lex_data = json.loads(Path(lexicon_path).read_text(encoding="utf-8-sig"))
    report = reading_lexicon.analyze_lyrics(text, lex_data)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    with out_json.open("x", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    return {
        "outputs": [str(out_json.resolve())],
        "summary": report.get("summary") or {},
        "warnings": [],
    }


def _default_exec_auto_timing(
    lyrics_path: str,
    audio_path: str,
    out_lrc: Path,
    out_issues_json: Path,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    import auto_timing
    import lyrics as lyrics_mod

    text, _ = lyrics_mod.read_draft(lyrics_path)
    parsed_doc = auto_timing.parse_lrc_document(text)
    doc = auto_timing.auto_align_ctc(
        parsed_doc,
        audio_path,
        progress=lambda p, m: progress(f"[auto_timing] {p}% {m}"),
    )
    rendered = auto_timing.render_lrc_document(doc)
    out_lrc.parent.mkdir(parents=True, exist_ok=True)
    with out_lrc.open("x", encoding="utf-8-sig") as fh:
        fh.write(rendered)

    issues: list[dict[str, Any]] = []
    try:
        from qt_ui.timing_review import collect_timing_issues

        issues = collect_timing_issues(doc)
    except Exception:
        issues = []
    out_issues_json.parent.mkdir(parents=True, exist_ok=True)
    with out_issues_json.open("x", encoding="utf-8") as fh:
        json.dump({"timed_lrc": str(out_lrc.resolve()), "issue_count": len(issues), "issues": issues}, fh, ensure_ascii=False, indent=2)

    return {
        "outputs": [str(out_lrc.resolve()), str(out_issues_json.resolve())],
        "timed_lrc": str(out_lrc.resolve()),
        "issue_count": len(issues),
        "error_count": sum(1 for i in issues if i.get("severity") == "error"),
        "warnings": [],
    }


def _default_exec_ass(timed_lrc: str, out_ass: Path, style_dict: dict[str, Any], singer_roles: dict[str, Any] | None) -> dict[str, Any]:
    style = karaoke.Style(
        font=style_dict["font"],
        size=int(style_dict["size"]),
        outline=int(style_dict["outline"]),
        before=style_dict["before"],
        after=style_dict["after"],
        edge=style_dict["edge"],
        fit=bool(style_dict["fit"]),
        reading=style_dict["reading"],
    )
    warnings = karaoke.write_ass(timed_lrc, out_ass, style=style, singer_roles=singer_roles)
    return {"outputs": [str(out_ass.resolve())], "warnings": warnings}


def _default_exec_ae_lyrics(
    timed_lrc: str,
    out_jsx: Path,
    style_dict: dict[str, Any],
    singer_roles: dict[str, Any] | None,
) -> dict[str, Any]:
    import ae_lyrics

    res = ae_lyrics.write_ae_jsx(
        timed_lrc,
        out_jsx,
        fps=60.0,
        font=style_dict["font"],
        size=int(style_dict["size"]),
        before=style_dict["before"],
        after=style_dict["after"],
        reading=style_dict["reading"],
        singer_roles=singer_roles,
    )
    return {
        "outputs": [str(out_jsx.resolve())],
        "verified_in_ae": False,
        "line_count": int(res.get("line_count", 0)),
        "warnings": list(res.get("warnings") or []),
    }


def _default_exec_mad_build(
    materials_plan_path: str,
    audio_path: str,
    lyrics_path: str,
    out_dir: Path,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    import workflow as mad_workflow

    cfg = json.loads(Path(materials_plan_path).read_text(encoding="utf-8-sig"))
    cfg["audio"] = str(Path(audio_path).resolve())
    cfg["output"] = str(out_dir.resolve())
    if lyrics_path:
        cfg["lyrics"] = str(Path(lyrics_path).resolve())
    out_folder = mad_workflow.build(cfg, status=progress)
    proj_file = (out_folder / "mad_project.json").resolve()
    return {"outputs": [str(proj_file)], "mad_project_file": str(proj_file), "warnings": []}


def _default_exec_mad_render(
    mad_project_file: str,
    out_mp4: Path,
    fps: int,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    import project_ir as ir
    import render as mad_render

    sess = ir.TimelineSession.load(mad_project_file)
    mad_render.render(
        sess.project,
        out_mp4,
        rate=int(fps),
        progress=lambda cur, tot: progress(f"[mad_render] 片段 {cur + 1}/{tot}"),
    )
    return {"outputs": [str(out_mp4.resolve())], "background_video": str(out_mp4.resolve()), "warnings": []}


def _default_exec_mad_quality(mad_project_file: str, out_json: Path) -> dict[str, Any]:
    import project_ir as ir
    import quality as mad_quality

    sess = ir.TimelineSession.load(mad_project_file)
    lib = ir.load_shot_library(sess.project, sess.path)
    report = mad_quality.inspect(sess.project, lib, deep=False)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    with out_json.open("x", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    return {
        "outputs": [str(out_json.resolve())],
        "errors": int(report.get("errors", 0)),
        "issues": len(report.get("issues", [])),
        "warnings": [],
    }


def _default_exec_qc_subtitle_pixels(
    ass_path: str,
    out_json: Path,
    out_sheet: Path,
    max_samples: int,
) -> dict[str, Any]:
    import subtitle_pixels

    report = subtitle_pixels.inspect_subtitles(ass_path, max_samples=int(max_samples), sheet=out_sheet)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    with out_json.open("x", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    outs = [str(out_json.resolve())]
    if out_sheet.is_file():
        outs.append(str(out_sheet.resolve()))
    blocking_codes = {"edge_touch", "collision", "no_visible_glyph"}
    blocking = sum(1 for f in report.get("findings") or [] if f.get("code") in blocking_codes)
    return {
        "outputs": outs,
        "finding_count": int(report.get("finding_count", 0)),
        "blocking_count": blocking,
        "missing_fonts": list(report.get("missing_fonts") or []),
        "warnings": list(report.get("warnings") or []),
    }


def _default_exec_qc_nico_pixels(timed_lrc, video, config, roles, out_json, max_samples):
    import lyrics
    import n3_model
    import nico_renderer

    report = nico_renderer.inspect_pixels_subprocess(
        lyrics.read_draft(timed_lrc)[0], n3_model.NicoKaraConfig.from_dict(config),
        video, roles, max_samples)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    with out_json.open("x", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    return dict(report, outputs=[str(out_json.resolve())])


def _default_exec_qc_audio_drift(
    reference_audio: str,
    targets: dict[str, str],
    out_json: Path,
) -> dict[str, Any]:
    import audio_drift

    results: dict[str, Any] = {}
    blocking = 0
    for name, path in targets.items():
        res = audio_drift.analyze_drift(reference_audio, path)
        results[name] = res
        if res.get("classification") in ("gradual_drift", "local_splice"):
            blocking += 1
    payload = {"reference": reference_audio, "targets": results, "blocking_count": blocking}
    out_json.parent.mkdir(parents=True, exist_ok=True)
    with out_json.open("x", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return {
        "outputs": [str(out_json.resolve())],
        "classifications": {k: v.get("classification") for k, v in results.items()},
        "blocking_count": blocking,
        "warnings": [],
    }


def _default_exec_qc_transitions(
    mad_project_file: str,
    video_path: str,
    out_json: Path,
    out_sheet: Path,
) -> dict[str, Any]:
    import transition_qc

    report = transition_qc.inspect_transitions(mad_project_file, video_path, sheet=out_sheet)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    with out_json.open("x", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    outs = [str(out_json.resolve())]
    if out_sheet.is_file():
        outs.append(str(out_sheet.resolve()))
    high_conf = sum(1 for f in report.get("findings") or [] if f.get("confidence", "high") != "low")
    return {
        "outputs": outs,
        "finding_count": int(report.get("finding_count", 0)),
        "blocking_count": high_conf,
        "coverage_complete": report["coverage_complete"],
        "warnings": list(report.get("warnings") or []),
    }


def _default_exec_n3proj(
    timed_lrc: str, out_path: Path, config: dict[str, Any], video: str, audio: str
) -> dict[str, Any]:
    import n3_model

    out, notes = n3_model.save_n3proj(n3_model.NicoKaraConfig.from_dict(config), timed_lrc, out_path,
                                     video_path=video, audio_path=audio, overwrite=False)
    return {"outputs": [str(out)], "warnings": notes, "verified_in_nicokara": False}


def _default_exec_delivery_nico(
    video_path: str,
    tracks: dict[str, str],
    out_folder: Path,
    timed_lrc: str,
    nico_config: dict[str, Any],
    singer_roles: dict[str, Any] | None,
    fmt: str,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    import lyrics

    lines, notes = karaoke.parse_lrc(lyrics.read_draft(timed_lrc)[0])
    if any("跳过" in note for note in notes):
        raise ValueError("逐字 LRC 有未打轴的歌词行；请修复，不会交付漏行的 Nico 成片。")
    if singer_roles:
        # Same shared line-role schema as ASS; don't silently ignore broken IDs.
        karaoke._role_styles(singer_roles, lines, notes)
    outputs = delivery.deliver(video_path, tracks, out_folder, fmt=fmt, nico_lrc=timed_lrc,
                               nico_config=nico_config, nico_roles=singer_roles, progress=progress)
    return {"outputs": list(outputs.values()), "delivered": outputs, "warnings": notes}


def _default_exec_delivery(
    video_path: str,
    tracks: dict[str, str],
    out_folder: Path,
    ass_path: str | None,
    fmt: str,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    outputs = delivery.deliver(video_path, tracks, out_folder, ass=ass_path, fmt=fmt, progress=progress)
    return {"outputs": list(outputs.values()), "delivered": outputs, "warnings": []}


def _save_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    write_json_atomic(state_path, state)


# --------------------------------------------------------------------------- Run & Resume Engine
def _step_needs_run(
    prev_step: dict[str, Any] | None,
    cur_fps: dict[str, dict[str, Any]],
    cur_params_hash: str,
    upstream_changed: bool,
) -> tuple[bool, str]:
    if prev_step is None:
        return True, "首次执行"
    if prev_step.get("status") != "done":
        return True, f"上次状态为 {prev_step.get('status')}，需要重试/补跑"
    if upstream_changed:
        return True, "上游步骤产物已更新"
    if prev_step.get("params_hash") != cur_params_hash:
        return True, "参数已变更"
    if prev_step.get("input_fingerprints") != cur_fps:
        return True, "输入文件指纹已变更"
    prev_outputs = prev_step.get("outputs") or []
    if not prev_outputs or any(not Path(p).is_file() for p in prev_outputs):
        return True, "上次产物缺失，重新生成至新路径"
    if "report_fingerprint" in prev_step and prev_step["report_fingerprint"] != file_fingerprint(prev_outputs[0]):
        return True, "质检报告已更改，重新检查"
    return False, "输入指纹与产物均未变化，复用已有结果"


def _qc_report_fingerprint(path: Path, result: dict[str, Any], *, nico: bool = False) -> dict[str, Any]:
    """A missing report or an unchecked result must never count as a clean gate."""
    count = result.get("blocking_count")
    if type(count) is not int or count < 0 or not path.is_file() or not path.stat().st_size:
        raise ValueError("缺少有效的质检报告或阻断项计数")
    if nico:
        report = json.loads(path.read_text(encoding="utf-8-sig"))
        if (result.get("engine") != "nico" or report.get("engine") != "nico"
                or not isinstance(report.get("samples"), list) or not report["samples"]
                or int(report.get("line_count", 0)) <= 0 or report.get("blocking_count") != count):
            raise ValueError("未取得有效的 Nico 原生像素报告")
    return file_fingerprint(str(path))


def _execute_workflow(
    state: dict[str, Any],
    manifest_data: dict[str, Any],
    *,
    review_override: bool | None = None,
    executors: dict[str, Callable[..., dict[str, Any]]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    prog = progress or (lambda _msg: None)
    execs = executors or {}
    exec_separate = execs.get("audio_separate", _default_exec_separate)
    exec_lexicon = execs.get("reading_lexicon", _default_exec_reading_lexicon)
    exec_auto_timing = execs.get("auto_timing", _default_exec_auto_timing)
    exec_ass = execs.get("ass", _default_exec_ass)
    exec_ae_lyrics = execs.get("ae_lyrics", _default_exec_ae_lyrics)
    exec_mad_build = execs.get("mad_build", _default_exec_mad_build)
    exec_mad_render = execs.get("mad_render", _default_exec_mad_render)
    exec_mad_quality = execs.get("mad_quality", _default_exec_mad_quality)
    exec_qc_sub = execs.get("qc_subtitle_pixels", _default_exec_qc_subtitle_pixels)
    exec_qc_nico = execs.get("qc_nico_pixels", _default_exec_qc_nico_pixels)
    exec_qc_drift = execs.get("qc_audio_drift", _default_exec_qc_audio_drift)
    exec_qc_trans = execs.get("qc_transitions", _default_exec_qc_transitions)
    exec_delivery = execs.get("delivery", _default_exec_delivery)
    exec_delivery_nico = execs.get("delivery_nico", _default_exec_delivery_nico)
    exec_n3proj = execs.get("nico", _default_exec_n3proj)

    work_dir = Path(state["work_dir"]).resolve()
    base_dir = Path(state["base_dir"]).resolve()
    state_path = work_dir / STATE_FILENAME
    params = state["params"]
    if params.get("strict_qc"):
        params["qc_gates"] = True
    subtitle_engine = str(params.get("subtitle_engine") or "ass")
    _require_subtitle_engine(subtitle_engine)
    use_nico = subtitle_engine == "nico"
    export_n3proj = bool(params.get("export_n3proj"))
    needs_nico = export_n3proj or (use_nico and (params.get("deliver_enabled") or params.get("qc_gates")))
    nico_cfg = _extract_nico_config(manifest_data, base_dir) if needs_nico else None

    run_seq = int(state.get("run_seq", 0)) + 1
    state["run_seq"] = run_seq
    tag = f"r{run_seq:03d}"

    preset_style, _preset_roles, _preset_path = _load_style_preset(params.get("style_preset") or None)
    inputs = _discover_inputs(
        manifest_data,
        base_dir,
        materials_plan=params.get("materials_plan") or None,
        background=params.get("background") or None,
        singer_roles_override=params.get("singer_roles"),
        lexicon=params.get("lexicon") or None,
    )
    style = _extract_ass_style(manifest_data, overrides=params.get("ass_style"), preset_style=preset_style)
    cmds = _suggested_commands(inputs)
    prev_steps: dict[str, dict[str, Any]] = state.get("steps") or {}
    new_steps: dict[str, dict[str, Any]] = copy.deepcopy(prev_steps)
    # Keep previous reports eligible for explicit reuse only. The current run
    # may have disabled QC, switched engines or removed a source/target.
    state.pop("qc_summary", None)
    for gate in ("qc_subtitle_pixels", "qc_audio_drift", "qc_transitions"):
        new_steps.pop(gate, None)
    recomputed: list[str] = []

    # Active resolved assets that can be produced by upstream stages
    active_inst = inputs["instrumental_audio"]
    active_vocals = inputs["vocals_audio"]
    active_chorus = inputs["chorus_audio"]
    active_timed_lrc = inputs["timed_lrc"]
    active_bg = inputs["background_video"]
    audio_changed = False
    timing_changed = False

    # ---- Optional Step A: Audio Separation ----
    auto_sep_mode = str(params.get("auto_separate") or "")
    audio_backend = str(params.get("audio_backend") or "auto")
    if auto_sep_mode:
        need_off = auto_sep_mode in ("off", "both") and not active_inst
        need_chorus = auto_sep_mode in ("chorus", "both") and not active_chorus
        if not need_off and not need_chorus:
            new_steps["audio_separate"] = {
                "status": "reused",
                "run_seq": run_seq,
                "reason": "复用清单已有伴奏/和声音轨，跳过重复分离",
                "outputs": [p for p in (active_inst, active_vocals, active_chorus) if p],
                "error": "",
            }
        elif not inputs["source_audio"]:
            new_steps["audio_separate"] = {
                "status": "awaiting_confirmation",
                "reason": "缺少原唱音频 source_audio，无法执行自动分离",
                "outputs": [],
                "error": "",
            }
        else:
            sep_fps = {"source_audio": file_fingerprint(inputs["source_audio"])}
            if active_vocals:
                sep_fps["existing_vocals"] = file_fingerprint(active_vocals)
            sep_ph = _params_hash({"mode": auto_sep_mode, "backend": audio_backend})
            need, why = _step_needs_run(prev_steps.get("audio_separate"), sep_fps, sep_ph, False)
            if not need:
                prev_s = prev_steps["audio_separate"]
                active_inst = active_inst or str(prev_s.get("instrumental_audio") or "")
                active_vocals = active_vocals or str(prev_s.get("vocals_audio") or "")
                active_chorus = active_chorus or str(prev_s.get("chorus_audio") or "")
                new_steps["audio_separate"] = {**prev_s, "reused_on_run": run_seq, "reason": why}
            else:
                out_sep_dir = work_dir / "audio" / tag
                prog(f"[audio_separate] {why} -> {out_sep_dir.name}")
                try:
                    res = exec_separate(
                        inputs["source_audio"],
                        out_sep_dir,
                        mode=auto_sep_mode,
                        backend=audio_backend,
                        existing_vocals=active_vocals,
                        lyrics_path=active_timed_lrc or inputs["lyrics_file"],
                        progress=prog,
                    )
                    active_inst = active_inst or str(res.get("instrumental_audio") or "")
                    active_vocals = active_vocals or str(res.get("vocals_audio") or "")
                    active_chorus = active_chorus or str(res.get("chorus_audio") or "")
                    audio_changed = True
                    recomputed.append("audio_separate")
                    new_steps["audio_separate"] = {
                        "status": "done",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": sep_fps,
                        "params_hash": sep_ph,
                        "outputs": list(res.get("outputs") or []),
                        "instrumental_audio": active_inst,
                        "vocals_audio": active_vocals,
                        "chorus_audio": active_chorus,
                        "warnings": list(res.get("warnings") or []),
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["audio_separate"] = {
                        "status": "failed",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": sep_fps,
                        "params_hash": sep_ph,
                        "outputs": [],
                        "error": str(exc),
                    }
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Optional Step B: Reading Lexicon Proofreading (read-only) ----
    if inputs["lexicon"] and (active_timed_lrc or inputs["lyrics_file"]):
        lyr_for_lex = active_timed_lrc or inputs["lyrics_file"]
        lex_fps = {
            "lyrics": _lyric_fingerprint(lyr_for_lex),
            "lexicon": file_fingerprint(inputs["lexicon"]),
        }
        lex_ph = _params_hash({"tool": "reading_lexicon"})
        need, why = _step_needs_run(prev_steps.get("reading_lexicon"), lex_fps, lex_ph, False)
        if not need:
            new_steps["reading_lexicon"] = {**prev_steps["reading_lexicon"], "reused_on_run": run_seq, "reason": why}
        else:
            out_lex = work_dir / "qc" / f"reading_lexicon_{tag}.json"
            prog(f"[reading_lexicon] {why} -> {out_lex.name}")
            try:
                res = exec_lexicon(lyr_for_lex, inputs["lexicon"], out_lex)
                recomputed.append("reading_lexicon")
                new_steps["reading_lexicon"] = {
                    "status": "done",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": lex_fps,
                    "params_hash": lex_ph,
                    "outputs": list(res.get("outputs") or [str(out_lex.resolve())]),
                    "summary": res.get("summary") or {},
                    "error": "",
                }
            except Exception as exc:
                new_steps["reading_lexicon"] = {
                    "status": "failed",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": lex_fps,
                    "params_hash": lex_ph,
                    "outputs": [],
                    "error": str(exc),
                }
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Optional Step C: CTC Auto-Timing ----
    if params.get("auto_timing"):
        if active_timed_lrc:
            new_steps["auto_timing"] = {
                "status": "reused",
                "run_seq": run_seq,
                "reason": "已有人工逐字时间轴 timed_lrc，跳过自动打轴",
                "outputs": [active_timed_lrc],
                "error": "",
            }
        else:
            timing_audio = active_vocals or inputs["source_audio"]
            if not inputs["lyrics_file"] or not timing_audio:
                new_steps["auto_timing"] = {
                    "status": "awaiting_confirmation",
                    "reason": "缺少歌词文件或人声/原唱音频，无法执行 CTC 自动打轴",
                    "suggested_command": cmds.get("auto_timing", ""),
                    "outputs": [],
                    "error": "",
                }
            else:
                tm_fps = {
                    "lyrics_file": _lyric_fingerprint(inputs["lyrics_file"]),
                    "audio": file_fingerprint(timing_audio),
                }
                tm_ph = _params_hash({"engine": "ctc"})
                need, why = _step_needs_run(prev_steps.get("auto_timing"), tm_fps, tm_ph, audio_changed)
                if not need:
                    prev_tm = prev_steps["auto_timing"]
                    active_timed_lrc = str(prev_tm.get("timed_lrc") or (prev_tm.get("outputs") or [""])[0])
                    new_steps["auto_timing"] = {**prev_tm, "reused_on_run": run_seq, "reason": why}
                else:
                    out_lrc = work_dir / "timing" / f"draft_{tag}.lrc"
                    out_issues = work_dir / "qc" / f"timing_issues_{tag}.json"
                    prog(f"[auto_timing] {why} -> {out_lrc.name}")
                    try:
                        res = exec_auto_timing(inputs["lyrics_file"], timing_audio, out_lrc, out_issues, prog)
                        active_timed_lrc = str(res.get("timed_lrc") or out_lrc.resolve())
                        timing_changed = True
                        recomputed.append("auto_timing")
                        new_steps["auto_timing"] = {
                            "status": "done",
                            "run_seq": run_seq,
                            "reason": why,
                            "input_fingerprints": tm_fps,
                            "params_hash": tm_ph,
                            "outputs": list(res.get("outputs") or [active_timed_lrc]),
                            "timed_lrc": active_timed_lrc,
                            "issue_count": int(res.get("issue_count", 0)),
                            "error_count": int(res.get("error_count", 0)),
                            "error": "",
                        }
                    except Exception as exc:
                        new_steps["auto_timing"] = {
                            "status": "failed",
                            "run_seq": run_seq,
                            "reason": why,
                            "input_fingerprints": tm_fps,
                            "params_hash": tm_ph,
                            "outputs": [],
                            "error": str(exc),
                        }
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Human Review Gate (Ruby & Timing manual check checkpoint) ----
    review_blocked = False
    auto_timing_step = new_steps.get("auto_timing") or {}
    lex_step = new_steps.get("reading_lexicon") or {}
    lex_pending = int((lex_step.get("summary") or {}).get("suggest", 0)) + int((lex_step.get("summary") or {}).get("ambiguous", 0))
    ran_fresh_auto_timing = auto_timing_step.get("status") == "done"
    if params.get("require_review") and (ran_fresh_auto_timing or lex_pending > 0):
        gui_cmds = _build_review_gui_commands(
            lyrics_path=inputs["lyrics_file"],
            timed_lrc=active_timed_lrc,
            audio_path=inputs["source_audio"],
            vocals_path=active_vocals,
        )
        review_inputs = {
            "timed_lrc": _lyric_fingerprint(active_timed_lrc),
            "timing": auto_timing_step.get("input_fingerprints"),
            "lexicon": lex_step.get("input_fingerprints"),
        }
        previous_review = prev_steps.get("human_review") or {}
        # A stored confirmation applies only to the exact draft already reviewed.
        # A fresh draft generated during resume could not have been seen beforehand.
        confirmed = (
            previous_review.get("status") == "done"
            and previous_review.get("input_fingerprints") == review_inputs
        ) if review_override is None else bool(review_override)
        if state.get("mode") == "resume" and "auto_timing" in recomputed:
            confirmed = False
        params["review_confirmed"] = confirmed
        if confirmed:
            new_steps["human_review"] = {
                "status": "done",
                "run_seq": run_seq,
                "reason": "用户已确认注音与打轴核对结果，放行后续字幕与交付步骤",
                "gui_commands": gui_cmds,
                "outputs": [],
                "error": "",
            }
        else:
            review_blocked = True
            issue_n = int(auto_timing_step.get("issue_count", 0))
            new_steps["human_review"] = {
                "status": "awaiting_confirmation",
                "run_seq": run_seq,
                "reason": (
                    f"已生成注音/自动打轴初稿（打轴疑点 {issue_n} 处 · 词典待核对 {lex_pending} 处），"
                    "已强制暂停：请先向用户汇报并询问是否打开可视窗口手动核对，核对保存或用户确认跳过后执行 "
                    f'resume "{work_dir}" --confirm-review 继续。'
                ),
                "next_action": "STOP_AND_ASK_USER",
                "gui_commands": gui_cmds,
                "timed_lrc": active_timed_lrc,
                "lyrics_file": inputs["lyrics_file"],
                "audio": active_vocals or inputs["source_audio"],
                "outputs": [],
                "error": "",
            }
        new_steps["human_review"]["input_fingerprints"] = review_inputs
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Step 1: ASS ----
    ass_changed = False
    ass_artifact = ""
    if review_blocked:
        new_steps["ass"] = {
            "status": "awaiting_confirmation",
            "reason": "等待人工确认注音与打轴结果后生成 ASS（执行 resume --confirm-review 继续）",
            "outputs": [],
            "error": "",
        }
    elif not active_timed_lrc:
        new_steps["ass"] = {
            "status": "awaiting_confirmation",
            "reason": "缺少逐字时间轴 timed_lrc，已暂停该步骤，请先人工确认或打轴",
            "suggested_command": cmds.get("auto_timing", ""),
            "outputs": [],
            "error": "",
        }
    else:
        ass_fps = {"timed_lrc": _lyric_fingerprint(active_timed_lrc)}
        ass_ph = _params_hash({"style": style, "singer_roles": inputs["singer_roles"]})
        need, why = _step_needs_run(prev_steps.get("ass"), ass_fps, ass_ph, timing_changed)
        if not need:
            ass_artifact = prev_steps["ass"]["outputs"][0]
            new_steps["ass"] = {**prev_steps["ass"], "reused_on_run": run_seq, "reason": why}
        else:
            out_ass = work_dir / "ass" / f"karaoke_{tag}.ass"
            prog(f"[ass] {why} -> {out_ass.name}")
            try:
                res = exec_ass(active_timed_lrc, out_ass, style, inputs["singer_roles"])
                outs = list(res.get("outputs") or [str(out_ass.resolve())])
                ass_artifact = outs[0] if outs else ""
                ass_changed = True
                recomputed.append("ass")
                new_steps["ass"] = {
                    "status": "done",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": ass_fps,
                    "params_hash": ass_ph,
                    "outputs": outs,
                    "warnings": list(res.get("warnings") or []),
                    "error": "",
                }
            except Exception as exc:
                new_steps["ass"] = {
                    "status": "failed",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": ass_fps,
                    "params_hash": ass_ph,
                    "outputs": [],
                    "error": str(exc),
                }
    state["steps"] = new_steps
    _save_state_atomic(state_path, state)

    # ---- Optional Step 1b: AE Editable Lyrics (.jsx) ----
    if params.get("export_ae_jsx"):
        if review_blocked:
            new_steps["ae_lyrics"] = {
                "status": "awaiting_confirmation",
                "reason": "等待人工确认注音与打轴结果后导出 AE 字幕脚本",
                "outputs": [],
                "error": "",
            }
        elif not active_timed_lrc:
            new_steps["ae_lyrics"] = {
                "status": "skipped",
                "reason": "缺少逐字时间轴，跳过 AE 字幕脚本导出",
                "outputs": [],
                "error": "",
            }
        else:
            ae_fps = {"timed_lrc": _lyric_fingerprint(active_timed_lrc)}
            ae_ph = _params_hash({"style": style, "singer_roles": inputs["singer_roles"], "fps": 60.0})
            need, why = _step_needs_run(prev_steps.get("ae_lyrics"), ae_fps, ae_ph, timing_changed)
            if not need:
                new_steps["ae_lyrics"] = {**prev_steps["ae_lyrics"], "reused_on_run": run_seq, "reason": why}
            else:
                out_jsx = work_dir / "ae" / f"lyrics_{tag}.jsx"
                prog(f"[ae_lyrics] {why} -> {out_jsx.name}")
                try:
                    res = exec_ae_lyrics(active_timed_lrc, out_jsx, style, inputs["singer_roles"])
                    recomputed.append("ae_lyrics")
                    new_steps["ae_lyrics"] = {
                        "status": "done",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": ae_fps,
                        "params_hash": ae_ph,
                        "outputs": list(res.get("outputs") or [str(out_jsx.resolve())]),
                        "verified_in_ae": False,
                        "warnings": list(res.get("warnings") or []),
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["ae_lyrics"] = {
                        "status": "failed",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": ae_fps,
                        "params_hash": ae_ph,
                        "outputs": [],
                        "error": str(exc),
                    }
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Step 2: MAD Project ----
    mad_changed = False
    active_mad_project = ""
    if inputs["mad_project_file"]:
        active_mad_project = inputs["mad_project_file"]
        mp_fps = {"mad_project_file": file_fingerprint(active_mad_project)}
        prev_mp = prev_steps.get("mad_project")
        if prev_mp and prev_mp.get("input_fingerprints") != mp_fps:
            mad_changed = True
        new_steps["mad_project"] = {
            "status": "reused",
            "run_seq": run_seq,
            "reason": "复用清单中已有 MAD 工程",
            "input_fingerprints": mp_fps,
            "outputs": [active_mad_project],
            "error": "",
        }
    elif inputs["materials_plan"] and inputs["source_audio"]:
        lyr_in = active_timed_lrc or inputs["lyrics_file"]
        mp_fps = {
            "materials_plan": file_fingerprint(inputs["materials_plan"]),
            "source_audio": file_fingerprint(inputs["source_audio"]),
        }
        if lyr_in:
            mp_fps["lyrics"] = file_fingerprint(lyr_in)
        mp_ph = _params_hash({"materials_plan": inputs["materials_plan"]})
        need, why = _step_needs_run(prev_steps.get("mad_project"), mp_fps, mp_ph, timing_changed)
        if not need:
            active_mad_project = prev_steps["mad_project"]["outputs"][0]
            new_steps["mad_project"] = {**prev_steps["mad_project"], "reused_on_run": run_seq, "reason": why}
        else:
            mad_out_dir = work_dir / f"mad_{tag}"
            prog(f"[mad_project] {why} -> {mad_out_dir.name}")
            try:
                res = exec_mad_build(inputs["materials_plan"], inputs["source_audio"], lyr_in, mad_out_dir, prog)
                outs = list(res.get("outputs") or [])
                active_mad_project = str(res.get("mad_project_file") or (outs[0] if outs else ""))
                mad_changed = True
                recomputed.append("mad_project")
                new_steps["mad_project"] = {
                    "status": "done",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": mp_fps,
                    "params_hash": mp_ph,
                    "outputs": outs or ([active_mad_project] if active_mad_project else []),
                    "warnings": list(res.get("warnings") or []),
                    "error": "",
                }
            except Exception as exc:
                new_steps["mad_project"] = {
                    "status": "failed",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": mp_fps,
                    "params_hash": mp_ph,
                    "outputs": [],
                    "error": str(exc),
                }
    elif active_bg:
        new_steps["mad_project"] = {
            "status": "reused_background",
            "run_seq": run_seq,
            "reason": "直接复用已有背景视频，跳过 MAD 初剪",
            "input_fingerprints": {"background_video": file_fingerprint(active_bg)},
            "outputs": [active_bg],
            "error": "",
        }
    else:
        new_steps["mad_project"] = {
            "status": "awaiting_confirmation",
            "reason": "缺少背景视频、MAD 工程或素材方案，停在待确认项",
            "suggested_command": cmds.get("mad_materials", ""),
            "outputs": [],
            "error": "",
        }
    state["steps"] = new_steps
    _save_state_atomic(state_path, state)

    # ---- Optional Step 2b: MAD Background Video Render ----
    bg_changed = False
    if params.get("render_mad"):
        if active_bg:
            new_steps["mad_render"] = {
                "status": "reused",
                "run_seq": run_seq,
                "reason": "已有可用背景视频，跳过 MAD 背景渲染",
                "outputs": [active_bg],
                "error": "",
            }
        elif not active_mad_project or not Path(active_mad_project).is_file():
            new_steps["mad_render"] = {
                "status": "awaiting_confirmation",
                "reason": "缺少可用 MAD 工程，无法渲染背景视频",
                "outputs": [],
                "error": "",
            }
        else:
            render_fps = int(params.get("render_fps") or 60)
            mr_fps = {"mad_project_file": file_fingerprint(active_mad_project)}
            mr_ph = _params_hash({"fps": render_fps})
            need, why = _step_needs_run(prev_steps.get("mad_render"), mr_fps, mr_ph, mad_changed)
            if not need:
                prev_mr = prev_steps["mad_render"]
                active_bg = str(prev_mr.get("background_video") or (prev_mr.get("outputs") or [""])[0])
                new_steps["mad_render"] = {**prev_mr, "reused_on_run": run_seq, "reason": why}
            else:
                out_bg = work_dir / "mad_render" / f"bg_{tag}.mp4"
                prog(f"[mad_render] {why} -> {out_bg.name}")
                try:
                    res = exec_mad_render(active_mad_project, out_bg, render_fps, prog)
                    active_bg = str(res.get("background_video") or out_bg.resolve())
                    bg_changed = True
                    recomputed.append("mad_render")
                    new_steps["mad_render"] = {
                        "status": "done",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": mr_fps,
                        "params_hash": mr_ph,
                        "outputs": list(res.get("outputs") or [active_bg]),
                        "background_video": active_bg,
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["mad_render"] = {
                        "status": "failed",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": mr_fps,
                        "params_hash": mr_ph,
                        "outputs": [],
                        "error": str(exc),
                    }
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Optional Step 2b: standalone native Nico project ----
    if export_n3proj:
        if review_blocked or not active_timed_lrc:
            new_steps["nico"] = {
                "status": "awaiting_confirmation",
                "reason": "请先完成注音与打轴的人工核对" if review_blocked else "缺少逐字时间轴，暂不能生成 N3 工程",
                "outputs": [],
                "error": "",
            }
        else:
            n3_audio = inputs["source_audio"] or active_inst or active_vocals or active_chorus
            n3_fps = {"timed_lrc": _lyric_fingerprint(active_timed_lrc),
                      "video": file_fingerprint(active_bg),
                      "audio": file_fingerprint(n3_audio)}
            n3_ph = _params_hash(nico_cfg)
            need, why = _step_needs_run(prev_steps.get("nico"), n3_fps, n3_ph, False)
            if not need:
                new_steps["nico"] = {**prev_steps["nico"], "reused_on_run": run_seq, "reason": why}
            else:
                out_path = work_dir / "nico" / f"karaoke_{tag}.n3proj"
                prog(f"[nico] {why} -> {out_path.name}")
                step = {"run_seq": run_seq, "reason": why,
                        "input_fingerprints": n3_fps, "params_hash": n3_ph, "outputs": []}
                try:
                    result = exec_n3proj(active_timed_lrc, out_path, nico_cfg, active_bg, n3_audio)
                    recomputed.append("nico")
                    step.update(result, status="done", error="")
                except Exception as exc:
                    step.update(status="failed", error=str(exc))
                new_steps["nico"] = step
        # Existing project API does not encode per-role brushes or full individual ruby.
        if new_steps["nico"]["status"] == "done":
            roles_note = "外部 .n3proj 暂不写入声部分色；内置 Nico 成片可保留它。"
            reference_note = "N3 工程不会写入参考侧车中的逐处注音；请在外部复核。"
            warnings = [w for w in new_steps["nico"].get("warnings", [])
                        if w not in (roles_note, reference_note)]
            roles = inputs["singer_roles"] or {}
            if roles.get("assignments") or roles.get("inline_harmony_role"):
                warnings.append(roles_note)
            if n3_fps["timed_lrc"].get("reference"):
                warnings.append(reference_note)
            new_steps["nico"]["warnings"] = warnings
    else:
        new_steps.pop("nico", None)

    # ---- Step 3: MAD Quality Report ----
    if active_mad_project and Path(active_mad_project).is_file():
        qc_fps = {"mad_project_file": file_fingerprint(active_mad_project)}
        qc_ph = _params_hash({"deep": False})
        need, why = _step_needs_run(prev_steps.get("mad_quality"), qc_fps, qc_ph, mad_changed)
        if not need:
            new_steps["mad_quality"] = {**prev_steps["mad_quality"], "reused_on_run": run_seq, "reason": why}
        else:
            out_qc = work_dir / "qc" / f"quality_{tag}.json"
            prog(f"[mad_quality] {why} -> {out_qc.name}")
            try:
                res = exec_mad_quality(active_mad_project, out_qc)
                outs = list(res.get("outputs") or [str(out_qc.resolve())])
                recomputed.append("mad_quality")
                new_steps["mad_quality"] = {
                    "status": "done",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": qc_fps,
                    "params_hash": qc_ph,
                    "outputs": outs,
                    "errors_in_report": int(res.get("errors", 0)),
                    "issues_in_report": int(res.get("issues", 0)),
                    "error": "",
                }
            except Exception as exc:
                new_steps["mad_quality"] = {
                    "status": "failed",
                    "run_seq": run_seq,
                    "reason": why,
                    "input_fingerprints": qc_fps,
                    "params_hash": qc_ph,
                    "outputs": [],
                    "error": str(exc),
                }
    else:
        new_steps["mad_quality"] = {
            "status": "skipped",
            "reason": "无待检 MAD 工程（复用背景或缺少素材方案）",
            "outputs": [],
            "error": "",
        }
    state["steps"] = new_steps
    _save_state_atomic(state_path, state)

    # ---- Optional Post-Run QC Gates (G subtitle_pixels, I audio_drift, F transition_qc) ----
    qc_blocking_reasons: list[str] = []
    if params.get("qc_gates"):
        qc_max_samples = int(params.get("qc_max_samples") or 16)
        # Gate 1: subtitle_pixels
        sp_fps = {}
        sp_params = {"max_samples": qc_max_samples, "engine": subtitle_engine}
        if review_blocked:
            qc_blocking_reasons.append("字幕像素质检等待人工确认注音与打轴结果")
        elif use_nico and active_timed_lrc:
            sp_fps["timed_lrc"] = _lyric_fingerprint(active_timed_lrc)
            if active_bg:
                sp_fps["background_video"] = file_fingerprint(active_bg)
            if nico_cfg["cue_font_file"]:
                sp_fps["cue_font"] = file_fingerprint(nico_cfg["cue_font_file"])
            sp_params.update(config=nico_cfg, singer_roles=inputs["singer_roles"], renderer=_NICO_RENDER_REVISION)
        elif not use_nico and ass_artifact and Path(ass_artifact).is_file():
            sp_fps = {"ass": file_fingerprint(ass_artifact)}
        elif use_nico or active_timed_lrc or manifest_data.get("timed_lrc") or params.get("auto_timing"):
            qc_blocking_reasons.append("字幕像素质检缺少时间轴或字幕文件")
        if sp_fps:
            sp_ph = _params_hash(sp_params)
            changed = (timing_changed or bg_changed) if use_nico else ass_changed
            need, why = _step_needs_run(prev_steps.get("qc_subtitle_pixels"), sp_fps, sp_ph, changed)
            if not need:
                new_steps["qc_subtitle_pixels"] = {**prev_steps["qc_subtitle_pixels"], "reused_on_run": run_seq, "reason": why}
            else:
                out_sp = work_dir / "qc" / f"subtitle_pixels_{tag}.json"
                out_sp_sheet = work_dir / "qc" / f"subtitle_issues_{tag}.png"
                prog(f"[qc_subtitle_pixels] {why} -> {out_sp.name}")
                try:
                    if use_nico:
                        res = exec_qc_nico(active_timed_lrc, active_bg, nico_cfg, inputs["singer_roles"],
                                           out_sp, qc_max_samples)
                    else:
                        res = exec_qc_sub(ass_artifact, out_sp, out_sp_sheet, qc_max_samples)
                    report_fp = _qc_report_fingerprint(out_sp, res, nico=use_nico)
                    recomputed.append("qc_subtitle_pixels")
                    new_steps["qc_subtitle_pixels"] = {
                        "status": "done",
                        "engine": subtitle_engine,
                        "report_fingerprint": report_fp,
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": sp_fps,
                        "params_hash": sp_ph,
                        "outputs": list(res.get("outputs") or [str(out_sp.resolve())]),
                        "finding_count": int(res.get("finding_count", 0)),
                        "blocking_count": int(res.get("blocking_count", 0)),
                        "missing_fonts": list(res.get("missing_fonts") or []),
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["qc_subtitle_pixels"] = {
                        "status": "failed",
                        "engine": subtitle_engine,
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": sp_fps,
                        "params_hash": sp_ph,
                        "outputs": [],
                        "error": str(exc),
                    }
            if int(new_steps["qc_subtitle_pixels"].get("blocking_count", 0)) > 0:
                qc_blocking_reasons.append(
                    f"字幕像素质检发现 {new_steps['qc_subtitle_pixels']['blocking_count']} 处异常"
                )

        # Gate 2: audio_drift
        drift_targets: dict[str, str] = {}
        if active_inst and Path(active_inst).is_file():
            drift_targets["off"] = active_inst
        if active_chorus and Path(active_chorus).is_file():
            drift_targets["chorus"] = active_chorus
        if inputs["source_audio"] and drift_targets:
            dr_fps = {"reference": file_fingerprint(inputs["source_audio"])}
            for k, p in drift_targets.items():
                dr_fps[f"target.{k}"] = file_fingerprint(p)
            dr_ph = _params_hash({"targets": sorted(drift_targets.keys())})
            need, why = _step_needs_run(prev_steps.get("qc_audio_drift"), dr_fps, dr_ph, audio_changed)
            if not need:
                new_steps["qc_audio_drift"] = {**prev_steps["qc_audio_drift"], "reused_on_run": run_seq, "reason": why}
            else:
                out_dr = work_dir / "qc" / f"audio_drift_{tag}.json"
                prog(f"[qc_audio_drift] {why} -> {out_dr.name}")
                try:
                    res = exec_qc_drift(inputs["source_audio"], drift_targets, out_dr)
                    report_fp = _qc_report_fingerprint(out_dr, res)
                    recomputed.append("qc_audio_drift")
                    new_steps["qc_audio_drift"] = {
                        "status": "done",
                        "report_fingerprint": report_fp,
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": dr_fps,
                        "params_hash": dr_ph,
                        "outputs": list(res.get("outputs") or [str(out_dr.resolve())]),
                        "classifications": res.get("classifications") or {},
                        "blocking_count": int(res.get("blocking_count", 0)),
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["qc_audio_drift"] = {
                        "status": "failed",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": dr_fps,
                        "params_hash": dr_ph,
                        "outputs": [],
                        "error": str(exc),
                    }
            if int(new_steps["qc_audio_drift"].get("blocking_count", 0)) > 0:
                qc_blocking_reasons.append(
                    f"音轨漂移质检发现 {new_steps['qc_audio_drift']['blocking_count']} 条音轨存在渐变漂移或局部剪切"
                )

        # Gate 3: transition_qc
        if active_mad_project and Path(active_mad_project).is_file() and active_bg and Path(active_bg).is_file():
            tq_fps = {
                "mad_project_file": file_fingerprint(active_mad_project),
                "background_video": file_fingerprint(active_bg),
            }
            tq_ph = _params_hash({"tool": "transition_qc", "coverage_version": 1})
            need, why = _step_needs_run(prev_steps.get("qc_transitions"), tq_fps, tq_ph, mad_changed or bg_changed)
            if not need:
                new_steps["qc_transitions"] = {**prev_steps["qc_transitions"], "reused_on_run": run_seq, "reason": why}
            else:
                out_tq = work_dir / "qc" / f"transition_qc_{tag}.json"
                out_tq_sheet = work_dir / "qc" / f"transition_issues_{tag}.png"
                prog(f"[qc_transitions] {why} -> {out_tq.name}")
                try:
                    res = exec_qc_trans(active_mad_project, active_bg, out_tq, out_tq_sheet)
                    report_fp = _qc_report_fingerprint(out_tq, res)
                    recomputed.append("qc_transitions")
                    new_steps["qc_transitions"] = {
                        "status": "done",
                        "coverage_complete": res.get("coverage_complete", True),
                        "warnings": list(res.get("warnings") or []),
                        "report_fingerprint": report_fp,
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": tq_fps,
                        "params_hash": tq_ph,
                        "outputs": list(res.get("outputs") or [str(out_tq.resolve())]),
                        "finding_count": int(res.get("finding_count", 0)),
                        "blocking_count": int(res.get("blocking_count", 0)),
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["qc_transitions"] = {
                        "status": "failed",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": tq_fps,
                        "params_hash": tq_ph,
                        "outputs": [],
                        "error": str(exc),
                    }
            if new_steps["qc_transitions"].get("coverage_complete") is False:
                qc_blocking_reasons.append("转场质检未能完整核验，请查看报告中的帧率、切点或首尾抽帧提示")
            if int(new_steps["qc_transitions"].get("blocking_count", 0)) > 0:
                qc_blocking_reasons.append(
                    f"转场质检发现 {new_steps['qc_transitions']['blocking_count']} 处异常单帧/黑帧/回闪"
                )

        if int(new_steps.get("mad_quality", {}).get("errors_in_report", 0)) > 0:
            qc_blocking_reasons.append(
                f"MAD 时间线质检存在 {new_steps['mad_quality']['errors_in_report']} 项错误"
            )

        for gate, label in (("qc_subtitle_pixels", "字幕像素"), ("qc_audio_drift", "音轨漂移"),
                            ("qc_transitions", "转场"), ("mad_quality", "MAD 时间线")):
            step = new_steps.get(gate, {})
            if step.get("status") == "failed":
                qc_blocking_reasons.append(f"{label}质检失败：{step.get('error', '')}")

        state["qc_summary"] = {
            "enabled": True,
            "strict_qc": bool(params.get("strict_qc")),
            "passed": len(qc_blocking_reasons) == 0,
            "subtitle_pixels_engine": subtitle_engine,
            "delivery_subtitle_engine": subtitle_engine,
            "blocking_reasons": qc_blocking_reasons,
        }
        state["steps"] = new_steps
        _save_state_atomic(state_path, state)

    # ---- Step 4: Optional Explicit Delivery ----
    if not params.get("deliver_enabled"):
        new_steps["delivery"] = {
            "status": "skipped",
            "reason": "默认停在工程与质检报告（未显式启用成片开关）",
            "outputs": [],
            "error": "",
        }
    elif review_blocked:
        new_steps["delivery"] = {
            "status": "awaiting_confirmation",
            "reason": "人工注音/打轴复核门禁已拦截成片交付，请先询问用户确认后再继续",
            "outputs": [],
            "error": "",
        }
    elif params.get("qc_gates") and params.get("strict_qc") and qc_blocking_reasons:
        new_steps["delivery"] = {
            "status": "awaiting_confirmation",
            "reason": "严格 QC 门禁已拦截成片交付，请先复核报告：" + "；".join(qc_blocking_reasons),
            "outputs": [],
            "error": "",
        }
    else:
        req_versions = list(params.get("versions") or [])
        fmt = str(params.get("fmt") or "mkv")
        track_map = {
            "on": inputs["source_audio"],
            "off": active_inst,
            "chorus": active_chorus,
        }
        missing_reasons: list[str] = []
        if not req_versions:
            missing_reasons.append("未指定交付版本")
        if not active_bg:
            missing_reasons.append("缺少可用背景视频")
        if use_nico and not active_timed_lrc:
            missing_reasons.append("内置 Nico 需要逐字时间轴（不会静默退回 ASS 或无字幕）")
        if not use_nico and active_timed_lrc and not ass_artifact:
            missing_reasons.append("ASS 未生成成功，不交付无字幕视频；请先修复字幕步骤")
        for v in req_versions:
            if not track_map.get(v):
                missing_reasons.append(f"缺少 {delivery.VERSIONS[v]} 音轨")
        if missing_reasons:
            new_steps["delivery"] = {
                "status": "awaiting_confirmation",
                "reason": "；".join(missing_reasons),
                "outputs": [],
                "error": "",
            }
        else:
            sel_tracks = {v: track_map[v] for v in req_versions}
            deliv_fps = {"background_video": file_fingerprint(active_bg)}
            for k, p in sel_tracks.items():
                deliv_fps[f"track.{k}"] = file_fingerprint(p)
            deliv_params = {"versions": req_versions, "fmt": fmt}
            if use_nico:
                deliv_fps["timed_lrc"] = _lyric_fingerprint(active_timed_lrc)
                if nico_cfg["cue_font_file"]:
                    deliv_fps["cue_font"] = file_fingerprint(nico_cfg["cue_font_file"])
                deliv_params.update(engine="nico", config=nico_cfg, singer_roles=inputs["singer_roles"],
                                    renderer=_NICO_RENDER_REVISION)
            elif ass_artifact:
                deliv_fps["ass"] = file_fingerprint(ass_artifact)
            deliv_ph = _params_hash(deliv_params)
            need, why = _step_needs_run(
                prev_steps.get("delivery"),
                deliv_fps,
                deliv_ph,
                (timing_changed if use_nico else ass_changed) or audio_changed or bg_changed,
            )
            if not need:
                new_steps["delivery"] = {**prev_steps["delivery"], "reused_on_run": run_seq, "reason": why}
            else:
                out_dir = work_dir / "delivery" / tag
                prog(f"[delivery] {why} -> {out_dir.name}")
                try:
                    if use_nico:
                        res = exec_delivery_nico(active_bg, sel_tracks, out_dir, active_timed_lrc,
                                                 nico_cfg, inputs["singer_roles"], fmt, prog)
                    else:
                        res = exec_delivery(active_bg, sel_tracks, out_dir, ass_artifact or None, fmt, prog)
                    outs = list(res.get("outputs") or [])
                    recomputed.append("delivery")
                    new_steps["delivery"] = {
                        "status": "done",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": deliv_fps,
                        "params_hash": deliv_ph,
                        "outputs": outs,
                        "delivered": res.get("delivered") or {},
                        "subtitle_engine": subtitle_engine if use_nico or ass_artifact else "none",
                        "warnings": list(res.get("warnings") or []),
                        "error": "",
                    }
                except Exception as exc:
                    new_steps["delivery"] = {
                        "status": "failed",
                        "run_seq": run_seq,
                        "reason": why,
                        "input_fingerprints": deliv_fps,
                        "params_hash": deliv_ph,
                        "outputs": [],
                        "error": str(exc),
                    }

    state["steps"] = new_steps
    state["last_recomputed"] = recomputed
    has_failed = any(s.get("status") == "failed" for s in new_steps.values())
    has_wait = any(s.get("status") == "awaiting_confirmation" for s in new_steps.values())
    state["overall_status"] = "failed" if has_failed else ("partial_awaiting_confirmation" if has_wait else "ok")

    # Optional user-requested local NLE handoff (ONLY when explicitly opted-in via open_in)
    open_in_req = str(params.get("open_in") or "").strip()
    if open_in_req and not has_failed:
        import nle_launcher

        canonical = nle_launcher.resolve_tool_key(open_in_req)
        target_file = ""
        if canonical == "after_effects":
            for cand in (
                (new_steps.get("ae_lyrics") or {}).get("outputs") or []
            ) + (
                (new_steps.get("mad") or {}).get("outputs") or []
            ):
                if str(cand).lower().endswith(".jsx") and Path(cand).is_file():
                    target_file = str(cand)
                    break
        elif canonical == "premiere":
            for cand in (new_steps.get("mad") or {}).get("outputs") or []:
                if str(cand).lower().endswith(".xml") and Path(cand).is_file():
                    target_file = str(cand)
                    break
        elif canonical == "audition":
            for cand in (
                (new_steps.get("mad") or {}).get("outputs") or []
            ) + (
                (new_steps.get("audio_separate") or {}).get("outputs") or []
            ):
                if str(cand).lower().endswith(".sesx") and Path(cand).is_file():
                    target_file = str(cand)
                    break
        elif canonical == "davinci":
            for cand in (new_steps.get("mad") or {}).get("outputs") or []:
                if str(cand).lower().endswith(".fcpxml") and Path(cand).is_file():
                    target_file = str(cand)
                    break
        elif canonical == "nicokara":
            for cand in (new_steps.get("nico") or {}).get("outputs") or []:
                if str(cand).lower().endswith(".n3proj") and Path(cand).is_file():
                    target_file = str(cand)
                    break
        if not target_file:
            deliv_outs = (new_steps.get("delivery") or {}).get("outputs") or []
            if deliv_outs and Path(deliv_outs[0]).is_file():
                target_file = str(deliv_outs[0])

        launch_fn = (executors or {}).get("open_in")
        if launch_fn is not None:
            state["local_nle_launch"] = launch_fn(canonical, target_file or None)
        else:
            state["local_nle_launch"] = nle_launcher.launch_tool(canonical, target_file or None)

    _save_state_atomic(state_path, state)
    return copy.deepcopy(state)


def run_song(
    manifest: dict[str, Any] | str | Path,
    work_dir: str | Path,
    *,
    base_dir: str | Path | None = None,
    materials_plan: str | Path | None = None,
    background: str | Path | None = None,
    ass_style: dict[str, Any] | None = None,
    style_preset: str | Path | None = None,
    singer_roles: dict[str, Any] | None = None,
    lexicon: str | Path | None = None,
    auto_separate: str = "",
    audio_backend: str = "auto",
    auto_timing: bool = False,
    export_ae_jsx: bool = False,
    render_mad: bool = False,
    render_fps: int = 60,
    qc_gates: bool = False,
    strict_qc: bool = False,
    qc_max_samples: int = 16,
    require_review: bool = False,
    review_confirmed: bool = False,
    deliver_enabled: bool = False,
    versions: list[str] | None = None,
    fmt: str = "mkv",
    subtitle_engine: str = "ass",
    export_n3proj: bool = False,
    open_in: str = "",
    executors: dict[str, Callable[..., dict[str, Any]]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute ready workflow steps into a brand-new working directory and persist ``runner_state.json``."""
    data, mpath, bdir = _load_manifest(manifest, base_dir=base_dir)
    _load_style_preset(style_preset)  # Fail early before creating work_dir
    _require_subtitle_engine(subtitle_engine)
    qc_gates = qc_gates or strict_qc
    if export_n3proj or ((deliver_enabled or qc_gates) and subtitle_engine == "nico"):
        _extract_nico_config(data, bdir)
    wdir = Path(work_dir).resolve()
    if wdir.exists() and any(wdir.iterdir()):
        raise FileExistsError(f"run 模式需要全新的空工作目录（已有内容请使用 resume 或另选目录）：{wdir}")

    req_versions = [v.strip() for v in (versions or []) if v and v.strip()]
    _validate_pipeline_options(
        auto_separate=auto_separate,
        audio_backend=audio_backend,
        render_fps=render_fps,
        fmt=fmt,
        versions=req_versions,
    )

    wdir.mkdir(parents=True, exist_ok=True)
    state = {
        "schema": STATE_SCHEMA,
        "mode": "run",
        "song_title": str(data.get("song_title") or bdir.name or "未命名单曲"),
        "manifest_path": mpath,
        "manifest_snapshot": data if not mpath else None,
        "base_dir": str(bdir),
        "work_dir": str(wdir),
        "state_file": str((wdir / STATE_FILENAME).resolve()),
        "run_seq": 0,
        "params": {
            "materials_plan": str(Path(materials_plan).resolve()) if materials_plan else "",
            "background": str(Path(background).resolve()) if background else "",
            "ass_style": dict(ass_style) if ass_style else {},
            "style_preset": str(Path(style_preset).resolve()) if style_preset else "",
            "singer_roles": copy.deepcopy(singer_roles) if singer_roles is not None else None,
            "lexicon": str(Path(lexicon).resolve()) if lexicon else "",
            "auto_separate": auto_separate,
            "audio_backend": audio_backend,
            "auto_timing": bool(auto_timing),
            "export_ae_jsx": bool(export_ae_jsx),
            "render_mad": bool(render_mad),
            "render_fps": int(render_fps),
            "qc_gates": bool(qc_gates),
            "strict_qc": bool(strict_qc),
            "qc_max_samples": int(qc_max_samples),
            "require_review": bool(require_review),
            "review_confirmed": bool(review_confirmed),
            "deliver_enabled": bool(deliver_enabled),
            "subtitle_engine": subtitle_engine,
            "export_n3proj": bool(export_n3proj),
            "versions": req_versions,
            "fmt": fmt,
            "open_in": str(open_in or ""),
        },
        "steps": {},
        "last_recomputed": [],
        "overall_status": "running",
    }
    return _execute_workflow(state, data, review_override=review_confirmed,
                             executors=executors, progress=progress)


def resume_song(
    state_or_work_dir: str | Path,
    *,
    manifest_override: dict[str, Any] | None = None,
    params_override: dict[str, Any] | None = None,
    executors: dict[str, Callable[..., dict[str, Any]]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Resume from ``runner_state.json``, recomputing only affected/missing/failed steps into new paths."""
    p = Path(state_or_work_dir).resolve()
    state_file = (p / STATE_FILENAME) if p.is_dir() else p
    if not state_file.is_file():
        raise FileNotFoundError(f"找不到断点状态文件：{state_file}")
    state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA:
        raise ValueError("断点状态文件版本或格式无效。")

    state["mode"] = "resume"
    if params_override:
        state.setdefault("params", {}).update(params_override)
    if manifest_override is not None:
        manifest_data = copy.deepcopy(manifest_override)
    elif state.get("manifest_path"):
        mpath = Path(state["manifest_path"])
        if not mpath.is_file():
            raise FileNotFoundError(f"原单曲清单已不存在：{mpath}")
        manifest_data = json.loads(mpath.read_text(encoding="utf-8-sig"))
    elif isinstance(state.get("manifest_snapshot"), dict):
        manifest_data = copy.deepcopy(state["manifest_snapshot"])
    else:
        raise ValueError("状态文件缺少 manifest_path 与 manifest_snapshot。")

    return _execute_workflow(state, manifest_data, review_override=(params_override or {}).get("review_confirmed"),
                             executors=executors, progress=progress)


# --------------------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="歌紡ぎ · 单曲全链路编排与断点续作（支持裸文件夹发现、全链路开关与 QC 门禁，默认停在工程与报告）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="只读扫描裸单曲目录，自动归类音频/歌词/模板/背景并生成清单 JSON")
    p_disc.add_argument("folder", type=Path, help="要扫描的单曲文件夹路径")
    p_disc.add_argument("--output", type=Path, default=None, help="可选：将生成的 manifest 写入指定新 JSON 文件（拒绝覆盖）")

    def _add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("manifest", type=Path, help="单曲清单 JSON（ProjectContext.to_dict()）或裸单曲文件夹")
        sp.add_argument("--base-dir", type=Path, default=None, help="可选：相对路径基准目录（默认清单/文件夹所在目录）")
        sp.add_argument("--materials-plan", type=Path, default=None, help="可选：显式 MAD 素材方案 JSON")
        sp.add_argument("--background", type=Path, default=None, help="可选：显式复用的背景视频")
        sp.add_argument("--reading", choices=karaoke.READINGS, default=None, help="覆盖注音模式")
        sp.add_argument("--style-preset", type=Path, default=None, help="可选：版本化字幕样式预设 JSON (style_presets)")
        sp.add_argument("--singer-roles", type=Path, default=None, help="可选：声部分色 JSON")
        sp.add_argument("--lexicon", type=Path, default=None, help="可选：个人读音词典 JSON（只读校对）")
        sp.add_argument(
            "--auto-separate",
            choices=("off", "chorus", "both"),
            default="",
            help="缺失伴奏/和声时自动运行本地分离（已有音轨绝不重跑）",
        )
        sp.add_argument(
            "--audio-backend",
            choices=("auto", "cuda", "directml", "cpu"),
            default="auto",
            help="自动分离推理后端（默认 auto）",
        )
        sp.add_argument("--auto-timing", action="store_true", help="缺少逐字 LRC 时自动运行 CTC 初稿打轴（不替换已有 LRC）")
        sp.add_argument("--export-ae-jsx", action="store_true", help="同时导出 60fps ES3 AE 可编辑字幕脚本 (.jsx)")
        sp.add_argument("--render-mad", action="store_true", help="缺少背景视频但有 MAD 工程时自动渲染背景 MP4")
        sp.add_argument("--render-fps", type=int, choices=(24, 30, 60), default=60, help="MAD 背景渲染帧率（默认 60）")
        sp.add_argument("--qc-gates", action="store_true", help="启用生成后自动质检门禁（字幕像素 + 音轨漂移 + 转场闪帧）")
        sp.add_argument("--strict-qc", action="store_true", help="启用质检，检查失败或检出阻断项时暂停交付等待复核")
        sp.add_argument("--no-strict-qc", action="store_true", help="关闭严格门禁（覆盖 --full-auto 默认的严格门禁）")
        sp.add_argument("--qc-max-samples", type=int, default=16, help="字幕像素质检抽样上限（默认 16）")
        sp.add_argument(
            "--require-review",
            action="store_true",
            help="在自动打轴/注音后强制暂停于人工核对门禁并输出 Qt 窗口启动命令（使用 --auto-timing / --full-auto 时默认开启）",
        )
        sp.add_argument(
            "--skip-review",
            action="store_true",
            help="显式跳过注音与打轴人工核对门禁（仅在用户明确授权跳过时使用）",
        )
        sp.add_argument(
            "--full-auto",
            action="store_true",
            help="一键全链路编排预设：自动补齐缺失伴奏/打轴 + 人工核对门禁 + 全套 QC 门禁 + 严格门禁（仍默认停在交付前，需 --deliver 才出片）",
        )
        sp.add_argument("--deliver", action="store_true", help="显式启用成片封装（默认关闭，停在工程与报告）")
        sp.add_argument("--versions", default="", help="启用 --deliver 时必填，逗号分隔：on,off,chorus")
        sp.add_argument("--fmt", choices=("mkv", "mp4"), default="mkv", help="交付封装格式（默认 mkv）")
        sp.add_argument("--subtitle-engine", choices=("ass", "nico"), default="ass",
                        help="成片字幕引擎；nico 使用第 5 步完整样式（仍需 --deliver）")
        sp.add_argument("--export-n3proj", action="store_true",
                        help="按第 5 步样式新建 NicoKara .n3proj 工程，不使用模板，不生成成片")
        sp.add_argument(
            "--open-in",
            choices=("", "ae", "pr", "au", "davinci", "nicokara"),
            default="",
            help="可选：执行完成后自动在指定的本机剪辑/字幕软件中打开对应产物（默认留空，绝不擅自启动外部软件）",
        )

    p_plan = sub.add_parser("plan", help="只读生成执行计划（零副作用，不写文件）")
    _add_common(p_plan)
    p_plan.add_argument("--work-dir", type=Path, default=None, help="可选：预估输出路径的工作目录")

    p_run = sub.add_parser("run", help="在新工作目录执行就绪步骤并保存 runner_state.json")
    _add_common(p_run)
    p_run.add_argument("--work-dir", type=Path, required=True, help="必填：全新输出工作目录")

    p_res = sub.add_parser("resume", help="读取 runner_state.json，仅重算受影响或缺失步骤并写至新路径")
    p_res.add_argument("state", type=Path, help="runner_state.json 或其所在工作目录")
    p_res.add_argument("--confirm-review", action="store_true", help="确认已完成注音与打轴人工核对，放行后续字幕与交付步骤")
    p_res.add_argument("--no-strict-qc", action="store_true", help="恢复时关闭严格 QC 门禁以继续交付")

    args = parser.parse_args(argv)
    try:
        if args.command == "discover":
            disc = discover_song_folder(args.folder)
            if args.output is not None:
                out_p = args.output.resolve()
                if out_p.exists():
                    raise FileExistsError(f"输出文件已存在，拒绝覆盖：{out_p}")
                out_p.parent.mkdir(parents=True, exist_ok=True)
                with out_p.open("x", encoding="utf-8") as fh:
                    json.dump(disc["manifest"], fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
            print(json.dumps(disc, ensure_ascii=False, indent=2))
            return 0

        if args.command == "resume":
            p_ov: dict[str, Any] = {}
            if args.no_strict_qc:
                p_ov["strict_qc"] = False
            if args.confirm_review:
                p_ov["review_confirmed"] = True
            result = resume_song(args.state, params_override=p_ov or None, progress=lambda m: print(m, file=sys.stderr))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("overall_status") != "failed" else 2

        style_ov = {"reading": args.reading} if args.reading else None
        roles_ov = None
        if args.singer_roles is not None:
            roles_ov = json.loads(args.singer_roles.resolve().read_text(encoding="utf-8-sig"))
        versions_list = [v.strip() for v in (args.versions or "").split(",") if v.strip()]

        auto_sep = args.auto_separate or ("both" if args.full_auto else "")
        auto_tm = bool(args.auto_timing or args.full_auto)
        qc_g = bool(args.qc_gates or args.full_auto)
        strict_q = False if args.no_strict_qc else bool(args.strict_qc or args.full_auto)
        req_rev = False if args.skip_review else bool(args.require_review or auto_tm)

        common_kw = dict(
            base_dir=args.base_dir,
            materials_plan=args.materials_plan,
            background=args.background,
            ass_style=style_ov,
            style_preset=args.style_preset,
            singer_roles=roles_ov,
            lexicon=args.lexicon,
            auto_separate=auto_sep,
            audio_backend=args.audio_backend,
            auto_timing=auto_tm,
            export_ae_jsx=bool(args.export_ae_jsx),
            render_mad=bool(args.render_mad),
            render_fps=int(args.render_fps),
            qc_gates=qc_g,
            strict_qc=strict_q,
            qc_max_samples=int(args.qc_max_samples),
            require_review=req_rev,
            deliver_enabled=bool(args.deliver),
            versions=versions_list,
            fmt=args.fmt,
            subtitle_engine=args.subtitle_engine,
            export_n3proj=bool(args.export_n3proj),
            open_in=str(args.open_in or ""),
        )

        if args.command == "plan":
            result = plan_song(args.manifest, work_dir=args.work_dir, **common_kw)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        result = run_song(
            args.manifest,
            args.work_dir,
            progress=lambda m: print(m, file=sys.stderr),
            **common_kw,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("overall_status") != "failed" else 2
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
