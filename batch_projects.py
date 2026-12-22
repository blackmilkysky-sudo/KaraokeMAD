"""Read-only multi-song planning and safe creation of independent song projects."""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import time
from typing import Any, Callable

from tempfile import TemporaryDirectory

from atomic_files import publish_new_files, write_json_atomic
import song_runner
from workflow_state import LEGACY_PROJECT_FILENAMES, PROJECT_FILENAME, SCHEMA_VERSION

PLAN = "utatsumugi.batch_project_plan.v1"
RESULT = "utatsumugi.batch_project_result.v1"
RUN_RESULT = "utatsumugi.batch_run_result.v1"
RUN_STATE_FILENAME = "batch_run_state.json"
BATCH_STEPS: tuple[str, ...] = ("separate", "align", "export_ass", "export_srt", "export_vtt")
BATCH_STEP_LABELS: dict[str, str] = {
    "separate": "伴奏与人声分离",
    "align": "AI 自动打轴初稿",
    "export_ass": "导出 ASS 字幕",
    "export_srt": "导出 SRT 字幕",
    "export_vtt": "导出 WebVTT 字幕",
}
MAX_SONGS = 200
_MAX_TEMPLATE_BYTES = 2 * 1024 * 1024
_PATH_KEYS = ("source_audio", "instrumental_audio", "vocals_audio", "chorus_audio",
              "lyrics_file", "timed_lrc", "nicokara_project", "mad_project_file")
_AUDIO_KEYS = frozenset(_PATH_KEYS[:4])
_LABELS = {"source_audio": "原唱", "instrumental_audio": "纯伴奏", "vocals_audio": "人声",
           "chorus_audio": "留和声", "lyrics_file": "歌词", "timed_lrc": "逐字轴",
           "nicokara_project": "NicoKara 工程", "mad_project_file": "MAD 工程",
           "background_video": "背景视频"}


def _template_style(path: Path | None) -> dict:
    if path is None:
        return {}
    if not path.is_file() or path.stat().st_size > _MAX_TEMPLATE_BYTES:
        raise ValueError("请选择 2 MiB 以内的歌紡ぎ工程清单作为样式模板。")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
        raise ValueError("样式模板须是歌紡ぎ保存的工程清单。")
    raw = data.get("extras")
    raw = raw if isinstance(raw, dict) else {}
    style = {}
    if isinstance(raw.get("ass_style"), dict) and raw["ass_style"]:
        style["ass_style"] = song_runner._extract_ass_style(data)
    if isinstance(raw.get("nicokara_studio"), dict) and raw["nicokara_studio"]:
        from n3_model import NicoKaraConfig
        nico = NicoKaraConfig.from_dict(raw["nicokara_studio"])
        # No file bindings, named singer assignments, or cue font path imports.
        nico.cue_font_file = ""
        style["nicokara_studio"] = nico.to_dict()
    if not style:
        raise ValueError("此模板没有已保存的字幕样式。请先到第 5 步保存样式，或不使用模板。")
    return style


def _competition(key: str, paths: list[str]) -> bool:
    if key not in _AUDIO_KEYS:
        return len(paths) > 1
    # A FLAC and an MP3 of the same name in the same folder are codec variants.
    # Same basename from different directories is not treated as the same take.
    return len({(str(p.parent).casefold(), p.stem.casefold()) for p in map(Path, paths)}) > 1


def _plan_song(folder: Path, dest: Path, style: dict) -> dict:
    src = song_runner.discover_song_folder(folder, follow_links=False, max_lyric_bytes=8 * 1024 * 1024)
    found, paths = src["manifest"], src["candidates"]
    if not any(paths[k] for k in (*_PATH_KEYS, "background_video", "mad_videos")):
        return {"status": "skipped", "reason": "未找到可绑定的歌曲素材。"}
    fields = {key: found[key] for key in _PATH_KEYS}
    background = found["exports"].get("mad_video", "")
    warnings, choices = list(src["notes"]), {}
    for key in (*_PATH_KEYS, "background_video"):
        candidates = paths[key]
        if _competition(key, candidates):
            warnings.append(f"{_LABELS[key]}有多个候选，未选定。")
            choices[key] = candidates
            if key == "background_video":
                background = ""
            else:
                fields[key] = ""
    if "timed_lrc" in choices and fields["lyrics_file"] in choices["timed_lrc"]:
        fields["lyrics_file"] = ""
    if not fields["source_audio"]:
        warnings.append("原唱留空，可打开工程后指定；不会自动解码或打轴。")
    if not (fields["timed_lrc"] or fields["lyrics_file"]):
        warnings.append("未绑定歌词，可打开工程后补入。")
    anchor = fields["lyrics_file"] or fields["timed_lrc"]
    sidecar = Path(anchor + ".reference.json") if anchor else None
    if sidecar and (song_runner._is_reparse_point(sidecar) or not sidecar.is_file()):
        sidecar = None
    extras = deepcopy(style)
    for key in ("references", "avoid_references"):
        if found["extras"].get(key):
            extras[key] = found["extras"][key]
    manifest = {
        "schema": SCHEMA_VERSION, "song_title": folder.name,
        **fields, "reference_json": str(sidecar) if sidecar else "",
        "mad_videos": found["mad_videos"], "mad_work_dir": str(dest / "mad"),
        "export_dir": str(dest / "exports"),
        "exports": {"mad_video": background} if background else {},
        "extras": extras,
    }
    return {"status": "review" if warnings else "ready", "manifest": manifest,
            "warnings": warnings, "candidates": choices}


def _safe_roots(source_dir, output_dir) -> tuple[Path, Path]:
    src, dst = (Path(s).expanduser().resolve() for s in (source_dir, output_dir))
    if not src.is_dir():
        raise ValueError(f"歌曲总目录不存在：{src}")
    if src == dst or src in dst.parents or dst in src.parents:
        raise ValueError("输入与输出目录不能相同或互相包含。")
    if dst.exists() and not dst.is_dir():
        raise ValueError(f"输出位置不是文件夹：{dst}")
    return src, dst


def plan_projects(source_dir, output_dir, *, template=None, progress=None) -> dict:
    """Inspect immediate song directories and draft only; no writes or launches."""
    src, dst = _safe_roots(source_dir, output_dir)
    template = Path(template).expanduser().resolve() if template else None
    style = _template_style(template)
    children = sorted((p for p in src.iterdir() if not p.name.startswith(".")),
                      key=lambda p: (p.name.casefold(), p.name))
    folders = [p for p in children if p.is_symlink() or p.is_dir()]
    if len(folders) > MAX_SONGS:
        raise ValueError(f"一次最多处理 {MAX_SONGS} 个歌曲目录；请分批选择。")
    taken = {p.name.casefold() for p in dst.iterdir()} if dst.is_dir() else set()
    items = []
    for folder in folders:
        dest = dst / folder.name
        item = {"title": folder.name, "source": str(folder), "destination": str(dest / PROJECT_FILENAME)}
        if progress:
            progress(f"扫描 {folder.name}")
        try:
            if song_runner._is_reparse_point(folder):
                detail = {"status": "skipped", "reason": "跳过链接或目录联接。"}
            elif any((folder / name).exists() or (folder / name).is_symlink()
                     for name in (PROJECT_FILENAME, *LEGACY_PROJECT_FILENAMES)):
                detail = {"status": "skipped", "reason": "源目录已有工程，保留原样。"}
            elif folder.name.casefold() in taken:
                detail = {"status": "skipped", "reason": "输出位置已经存在，不覆盖。"}
            else:
                taken.add(folder.name.casefold())
                detail = _plan_song(folder, dest, style)
        except (OSError, ValueError) as exc:
            detail = {"status": "error", "reason": str(exc)}
        items.append({**item, **detail})
    return {"schema": PLAN, "source": str(src), "output": str(dst),
            "template": str(template or ""), "items": items,
            "counts": dict(Counter(i["status"] for i in items))}


def _create_manifest(target: Path, manifest: dict) -> None:
    payload = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    folder = target.parent
    folder.mkdir()  # exclusive, even if the folder appeared since the preview
    owned_file = False
    try:
        with target.open("x", encoding="utf-8", newline="\n") as stream:
            owned_file = True
            stream.write(payload)
    except OSError:
        if owned_file:
            target.unlink(missing_ok=True)
        try:
            folder.rmdir()  # only remove our empty directory, never somebody else's files
        except OSError:
            pass
        raise


def create_projects(plan: dict, *, progress=None) -> dict:
    """Create previewed projects only; do not enact a stale or edited plan."""
    if plan.get("schema") != PLAN:
        raise ValueError("请先生成批量建歌计划。")
    checked = plan_projects(plan["source"], plan["output"], template=plan["template"])
    if checked != plan:
        raise ValueError("素材绑定、模板或保存位置有变化；请重新预览，再创建。")
    root = Path(checked["output"])
    if any(i["status"] in ("ready", "review") for i in checked["items"]):
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root or song_runner._is_reparse_point(root):
            raise ValueError("保存位置在预览后发生变化；请重新选择。")
    results = []
    for item in checked["items"]:
        result = {k: v for k, v in item.items() if k != "manifest"}
        if item["status"] in ("ready", "review"):
            if progress:
                progress(f"创建 {item['title']}")
            try:
                target = Path(item["destination"])
                if target.parent.parent.resolve() != root or song_runner._is_reparse_point(root):
                    raise OSError("保存位置在预览后发生变化。")
                _create_manifest(target, item["manifest"])
                result["status"] = "created"
            except FileExistsError:
                result.update(status="skipped", reason="创建时输出已出现，不覆盖。")
            except (OSError, ValueError) as exc:
                result.update(status="error", reason=str(exc))
        results.append(result)
    return {"schema": RESULT, "output": checked["output"], "items": results,
            "counts": dict(Counter(r["status"] for r in results))}


def discover_batch_projects(projects_or_dir: str | Path | list[str | Path]) -> list[Path]:
    """Return sorted utatsumugi.project.json files from a batch output directory or explicit list."""
    if isinstance(projects_or_dir, (str, Path)):
        root = Path(projects_or_dir).expanduser().resolve()
        if root.is_file():
            return [root]
        if not root.is_dir():
            raise ValueError(f"批量工程目录不存在：{root}")
        found: list[Path] = []
        for child in sorted(root.iterdir(), key=lambda p: (p.name.casefold(), p.name)):
            if not child.is_dir() or song_runner._is_reparse_point(child):
                continue
            cand = child / PROJECT_FILENAME
            if cand.is_file() and not song_runner._is_reparse_point(cand):
                found.append(cand.resolve())
        return found
    return [Path(p).expanduser().resolve() for p in projects_or_dir if Path(p).is_file()]


def _timing_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _has_file(raw) -> bool:
    return bool(raw and Path(raw).is_file())


def _timing_pending(data: dict) -> bool:
    extras = data.get("extras") or {}
    draft = extras.get("batch_timing_review") if isinstance(extras, dict) else None
    if not isinstance(draft, dict):
        return False
    path = data.get("timed_lrc")
    return not (_has_file(path) and draft.get("approved_sha256") == _timing_digest(Path(path)))


def approve_batch_timing(project: Path, *, expected_sha256: str | None = None) -> dict:
    """Explicitly approve the exact current bytes of the batch-generated timing."""
    project = project.resolve(strict=True)
    original = project.read_bytes()
    data = json.loads(original.decode("utf-8-sig"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
        raise ValueError("请选择歌紡ぎ单曲工程清单")
    marker = (data.get("extras") or {}).get("batch_timing_review")
    path = data.get("timed_lrc")
    if not isinstance(marker, dict) or not _has_file(path):
        raise ValueError("该工程没有可确认的批量打轴初稿")
    digest = _timing_digest(Path(path))
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("时间轴已变动，请重新复核保存的版本")
    marker["approved_sha256"] = digest
    if project.read_bytes() != original:
        raise ValueError("工程已改动，请重试")
    write_json_atomic(project, data)
    return {"items": [{"project": str(project), "status": "approved"}], "counts": {"approved": 1}}


def timing_review_snapshot(project: Path) -> dict:
    data = json.loads(project.read_text(encoding="utf-8-sig"))
    axis = Path(data.get("timed_lrc") or "")
    if not axis.is_file():
        raise ValueError("工程没有已保存的逐字轴")
    raw = axis.read_bytes()
    return {"path": str(axis.resolve()), "sha256": hashlib.sha256(raw).hexdigest(),
            "text": raw.decode("utf-8-sig")}


def _versioned_subtitle(step, lrc, out, style, roles, approved=None):
    import karaoke
    from dataclasses import asdict

    raw = lrc.read_bytes()
    if approved is not None and approved != hashlib.sha256(raw).hexdigest():
        raise ValueError("逐字轴已变动，请重新复核")
    style_data = asdict(style) if step == "export_ass" else {"reading": style.reading}
    spec = {"schema": 1, "lrc_sha256": hashlib.sha256(raw).hexdigest(), "format": step[7:],
            "style": style_data, "roles": roles if step == "export_ass" else None}
    key = hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode("utf8")).hexdigest()
    base = f"{lrc.stem}.{spec['format']}"
    for attempt in range(100):
        filename = base if attempt == 0 else f"{lrc.stem}-{key[:12]}{'' if attempt == 1 else '-' + str(attempt)}.{spec['format']}"
        target = out / filename
        metadata = out / (filename + ".batch.json")
        if target.is_file() and metadata.is_file():
            try:
                existing = json.loads(metadata.read_text(encoding="utf-8"))
                if existing == {**spec, "output_sha256": _timing_digest(target)}:
                    return target, "reused", spec["lrc_sha256"]
            except (OSError, ValueError):
                pass
        if target.exists() or metadata.exists():
            continue
        with TemporaryDirectory(dir=out) as pending:
            stage = Path(pending)
            input_path = stage / "source.lrc"
            input_path.write_bytes(raw)
            artifact = stage / filename
            if step == "export_ass":
                karaoke.write_ass(str(input_path), artifact, style, singer_roles=roles)
            else:
                writer = karaoke.write_srt if step == "export_srt" else karaoke.write_vtt
                writer(str(input_path), artifact, reading=style.reading)
            if _timing_digest(lrc) != spec["lrc_sha256"]:
                raise ValueError("保存的逐字轴在生成期间变动，请复核后重试")
            write_json_atomic(stage / metadata.name, {**spec, "output_sha256": _timing_digest(artifact)})
            try:
                publish_new_files(stage, out, [filename, metadata.name])
            except FileExistsError:
                continue
        return target, "done", spec["lrc_sha256"]
    raise FileExistsError("未找到可用的字幕版本文件名")


def preview_batch_projects(projects_or_dir, *, steps) -> dict:
    """Read-only action; reports available inputs and review gates, never executes steps."""
    if not steps or any(s not in BATCH_STEPS for s in steps):
        raise ValueError("无效批量步骤")
    items = []
    for project in discover_batch_projects(projects_or_dir):
        try:
            data = json.loads(project.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
                raise ValueError("无效工程清单")
            timed = _has_file(data.get("timed_lrc"))
            pending = _timing_pending(data)
            status = {}
            draft_planned = False
            for step in steps:
                if step == "separate":
                    ready = all(_has_file(data.get(k)) for k in ("instrumental_audio", "vocals_audio"))
                    status[step] = "existing" if ready else ("ready" if _has_file(data.get("source_audio")) else "missing_audio")
                elif step == "align":
                    lyric = _has_file(data.get("lyrics_file"))
                    audio = any(_has_file(data.get(k)) for k in ("vocals_audio", "source_audio"))
                    draft_planned = not timed and lyric and audio
                    status[step] = "existing" if timed else ("ready" if draft_planned else "missing_audio_or_lyrics")
                else:
                    status[step] = ("needs_review" if pending or draft_planned else
                                    ("ready" if timed else "missing_timed_lyrics"))
            items.append({"project": str(project), "title": str(data.get("song_title") or project.parent.name),
                          "status": "needs_review" if pending else "preview", "steps": status,
                          "manifest_sha256": _timing_digest(project),
                          "lrc_sha256": _timing_digest(Path(data["timed_lrc"])) if timed else "",
                          "reason": "; ".join(f"{BATCH_STEP_LABELS[k]}：{v}" for k, v in status.items())})
        except (OSError, ValueError) as exc:
            items.append({"project": str(project), "status": "error", "reason": str(exc)})
    return {"items": items, "counts": dict(Counter(x["status"] for x in items))}


def _run_single_song_steps(
    proj_file: Path,
    steps: tuple[str, ...],
    *,
    backend: str = "auto",
    check_pause_cancel: Callable[[], None],
    cancel_fn: Callable[[], bool],
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    data = json.loads(proj_file.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"工程清单格式无效：{proj_file}")
    proj_dir = proj_file.parent
    title = str(data.get("song_title") or proj_dir.name)
    exports = dict(data.get("exports") or {}) if isinstance(data.get("exports"), dict) else {}
    extras = dict(data.get("extras") or {}) if isinstance(data.get("extras"), dict) else {}
    step_logs: dict[str, str] = {}
    outputs: dict[str, str] = {}
    dirty = False

    def _rep(msg: str) -> None:
        if progress is not None:
            progress(f"[{title}] {msg}")

    def _save_manifest() -> None:
        nonlocal dirty
        if dirty:
            data["exports"] = exports
            data["extras"] = extras
            write_json_atomic(proj_file, data)
            dirty = False

    for step in steps:
        check_pause_cancel()
        if step == "separate":
            inst_p = str(data.get("instrumental_audio") or "")
            voc_p = str(data.get("vocals_audio") or "")
            if inst_p and Path(inst_p).is_file() and voc_p and Path(voc_p).is_file():
                step_logs[step] = "reused"
                outputs["instrumental_audio"] = inst_p
                outputs["vocals_audio"] = voc_p
                continue
            src = str(data.get("source_audio") or "")
            if not src or not Path(src).is_file():
                step_logs[step] = "skipped:缺少原唱音频"
                continue
            import separate as sep_mod

            out_dir = proj_dir / "audio" / "stems"
            _rep("正在分离伴奏与人声…")
            inst_out, voc_out = sep_mod.separate(
                src,
                out_dir,
                backend=backend,
                progress=lambda pct, msg: _rep(f"分离 {pct}% · {msg}"),
                cancelled=cancel_fn,
            )
            data["instrumental_audio"] = str(Path(inst_out).resolve())
            data["vocals_audio"] = str(Path(voc_out).resolve())
            outputs["instrumental_audio"] = data["instrumental_audio"]
            outputs["vocals_audio"] = data["vocals_audio"]
            step_logs[step] = "done"
            dirty = True
            _save_manifest()

        elif step == "align":
            timed = str(data.get("timed_lrc") or "")
            if timed and Path(timed).is_file():
                step_logs[step] = "reused"
                outputs["timed_lrc"] = timed
                continue
            lyr = str(data.get("lyrics_file") or "")
            aud = str(data.get("vocals_audio") or data.get("source_audio") or "")
            if not (lyr and Path(lyr).is_file()) or not (aud and Path(aud).is_file()):
                step_logs[step] = "skipped:缺少歌词或音频"
                continue
            import auto_timing as at
            import lyrics as lyrics_mod

            _rep("正在自动打轴初稿…")
            raw_text = lyrics_mod.read_draft(lyr)[0]
            aligned = at.auto_align(
                raw_text,
                aud,
                progress=lambda pct, msg: _rep(f"打轴 {pct}% · {msg}"),
                cancelled=cancel_fn,
            )
            out_lrc = proj_dir / "lyrics" / f"{Path(lyr).stem}_timed.lrc"
            out_lrc.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=out_lrc.parent) as pending:
                stage = Path(pending)
                (stage / out_lrc.name).write_text(at.render_lrc_document(aligned), encoding="utf-8")
                publish_new_files(stage, out_lrc.parent, [out_lrc.name])
            extras["batch_timing_review"] = {"approved_sha256": None}
            data["timed_lrc"] = str(out_lrc.resolve())
            outputs["timed_lrc"] = data["timed_lrc"]
            step_logs[step] = "done"
            dirty = True
            _save_manifest()

        elif step in ("export_ass", "export_srt", "export_vtt"):
            if _timing_pending(data):
                step_logs[step] = "skipped:批量打轴初稿待人工确认（approve-timing）"
                continue
            lrc = str(data.get("timed_lrc") or "")
            if not lrc or not Path(lrc).is_file():
                step_logs[step] = "skipped:缺少逐字 LRC"
                continue
            import karaoke

            exp_dir = Path(data.get("export_dir") or (proj_dir / "exports"))
            exp_dir.mkdir(parents=True, exist_ok=True)
            stem = Path(lrc).stem
            ass_style_raw = extras.get("ass_style") if isinstance(extras.get("ass_style"), dict) else {}
            style_obj = karaoke.Style(**{k: v for k, v in ass_style_raw.items() if hasattr(karaoke.Style, k)})
            roles = extras.get("singer_roles") if isinstance(extras.get("singer_roles"), dict) else None

            marker = extras.get("batch_timing_review") or {}
            target, step_logs[step], provenance = _versioned_subtitle(
                step, Path(lrc), exp_dir, style_obj, roles, marker.get("approved_sha256"))
            slot = "karaoke_" + step[7:]
            exports[slot] = outputs[slot] = str(target.resolve())
            dirty = True
            _save_manifest()

    _save_manifest()
    any_work = any(v == "done" for v in step_logs.values())
    all_skipped = all(v.startswith("skipped:") for v in step_logs.values())
    needs_review = any("待人工确认" in v for v in step_logs.values())
    status = ("needs_review" if needs_review else "skipped" if all_skipped else
              "partial" if any(v.startswith("skipped:") for v in step_logs.values()) else "done")
    reason = "; ".join(f"{BATCH_STEP_LABELS.get(k, k)}={v}" for k, v in step_logs.items())
    return {
        "title": title,
        "project": str(proj_file),
        "status": status,
        "changed": any_work,
        "steps": step_logs,
        "outputs": outputs,
        "reason": reason,
    }


def run_batch_projects(
    projects_or_dir: str | Path | list[str | Path],
    *,
    steps: tuple[str, ...] | list[str] = ("export_ass",),
    skip_completed: bool = True,
    backend: str = "auto",
    pause_event: Any = None,
    cancel_event: Any = None,
    progress: Callable[[str], None] | None = None,
    on_song_done: Callable[[dict[str, Any]], None] | None = None,
    state_file: str | Path | None = None,
) -> dict[str, Any]:
    """Execute selected non-destructive pipeline steps across a batch of song projects with pause/cancel/resume."""
    norm_steps = tuple(dict.fromkeys(str(s).strip() for s in steps if str(s).strip()))
    if not norm_steps or any(s not in BATCH_STEPS for s in norm_steps):
        raise ValueError(f"无效的批量执行步骤：{steps!r}（可选 {', '.join(BATCH_STEPS)}）")

    proj_files = discover_batch_projects(projects_or_dir)
    state_path: Path | None = None
    if state_file is not None:
        state_path = Path(state_file).expanduser().resolve()
    elif isinstance(projects_or_dir, (str, Path)) and Path(projects_or_dir).is_dir():
        state_path = Path(projects_or_dir).expanduser().resolve() / RUN_STATE_FILENAME

    saved_state: dict[str, Any] = {"schema": RUN_RESULT, "completed": {}}
    if state_path is not None and state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict) and isinstance(loaded.get("completed"), dict):
                saved_state = loaded
        except Exception:
            pass

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _check_pause_cancel() -> None:
        if _is_cancelled():
            raise InterruptedError("已取消批量任务")
        while pause_event is not None and pause_event.is_set():
            if _is_cancelled():
                raise InterruptedError("已取消批量任务")
            time.sleep(0.08)

    def _save_state() -> None:
        if state_path is not None:
            write_json_atomic(state_path, saved_state)

    results: list[dict[str, Any]] = []
    cancelled_flag = False

    for idx, pf in enumerate(proj_files, 1):
        key = str(pf.resolve())
        try:
            project_data = json.loads(pf.read_text(encoding="utf-8-sig"))
            title_hint = str(project_data.get("song_title") or pf.parent.name)
        except Exception:
            project_data = {}
            title_hint = pf.parent.name

        try:
            _check_pause_cancel()
        except InterruptedError as exc:
            cancelled_flag = True
            entry = {"title": title_hint, "project": key, "status": "cancelled", "reason": str(exc), "steps": {}, "outputs": {}}
            results.append(entry)
            if on_song_done is not None:
                on_song_done(entry)
            break

        prev_rec = saved_state.get("completed", {}).get(key)
        if skip_completed and isinstance(prev_rec, dict):
            prev_steps = set(prev_rec.get("steps_done") or [])
            prev_outs = prev_rec.get("outputs") or {}
            outputs_ok = all(Path(p).is_file() for p in prev_outs.values() if p)
            pending_exports = any(s.startswith("export_") for s in norm_steps) and _timing_pending(project_data)
            if (set(norm_steps).issubset(prev_steps) and outputs_ok and not pending_exports
                    and not any(s.startswith("export_") for s in norm_steps)):
                entry = {
                    "title": title_hint,
                    "project": key,
                    "status": "skipped",
                    "reason": "断点续跑：所选步骤已完成",
                    "steps": {s: "cached" for s in norm_steps},
                    "outputs": dict(prev_outs),
                }
                results.append(entry)
                if progress is not None:
                    progress(f"({idx}/{len(proj_files)}) 跳过已完成：{title_hint}")
                if on_song_done is not None:
                    on_song_done(entry)
                continue

        if progress is not None:
            progress(f"({idx}/{len(proj_files)}) 正在处理：{title_hint}")

        try:
            entry = _run_single_song_steps(
                pf,
                norm_steps,
                backend=backend,
                check_pause_cancel=_check_pause_cancel,
                cancel_fn=_is_cancelled,
                progress=progress,
            )
            if skip_completed and entry["status"] == "done" and all(v == "reused" for v in entry["steps"].values()):
                entry["status"] = "skipped"
                entry["reason"] = "所选步骤已完成，已核对当前输入与产物"
            results.append(entry)
            if entry["status"] in ("done", "partial", "needs_review"):
                done_set = set((prev_rec or {}).get("steps_done") or [])
                done_set.update(k for k, v in entry["steps"].items() if v in ("done", "reused"))
                merged_outs = dict((prev_rec or {}).get("outputs") or {})
                merged_outs.update(entry.get("outputs") or {})
                saved_state.setdefault("completed", {})[key] = {
                    "title": entry["title"],
                    "steps_done": sorted(done_set),
                    "outputs": merged_outs,
                }
                _save_state()
        except InterruptedError as exc:
            cancelled_flag = True
            entry = {"title": title_hint, "project": key, "status": "cancelled", "reason": str(exc), "steps": {}, "outputs": {}}
            results.append(entry)
            if on_song_done is not None:
                on_song_done(entry)
            break
        except Exception as exc:
            entry = {"title": title_hint, "project": key, "status": "error", "reason": str(exc), "steps": {}, "outputs": {}}
            results.append(entry)

        if on_song_done is not None:
            on_song_done(entry)

    _save_state()
    return {
        "schema": RUN_RESULT,
        "steps": list(norm_steps),
        "state_file": str(state_path) if state_path else "",
        "cancelled": cancelled_flag,
        "items": results,
        "counts": dict(Counter(r["status"] for r in results)),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="批量创建与执行歌紡ぎ单曲工程，支持断点续跑")
    parser.add_argument("action", choices=("plan", "create", "run", "approve-timing"))
    parser.add_argument("source", help="plan/create: 歌曲总目录；run: 已建批量工程目录；approve-timing: 人工复核后的单曲工程清单")
    parser.add_argument("output", nargs="?", default="", help="plan/create: 在源目录之外存放新工程")
    parser.add_argument("--template", help="可选：复用现有工程的字幕样式")
    parser.add_argument("--steps", default="export_ass", help="run 动作执行的逗号分隔步骤（separate,align,export_ass,export_srt,export_vtt）")
    parser.add_argument("--backend", default="auto", help="分离设备：auto / cuda / directml / cpu")
    parser.add_argument("--no-skip-completed", action="store_true", help="忽略断点记录，重新检查所有歌曲")
    parser.add_argument("--dry-run", action="store_true", help="仅预览 run 的输入就绪与待确认状态，不写文件")
    args = parser.parse_args(argv)
    try:
        if args.dry_run and args.action != "run":
            raise ValueError("--dry-run 仅用于 run")
        if args.action == "approve-timing":
            result = approve_batch_timing(Path(args.source))
        elif args.action == "run":
            step_list = [s.strip() for s in str(args.steps).split(",") if s.strip()]
            execute = preview_batch_projects if args.dry_run else run_batch_projects
            kwargs = {} if args.dry_run else {"skip_completed": not args.no_skip_completed, "backend": args.backend}
            result = execute(
                args.source,
                steps=step_list,
                **kwargs,
            )
        else:
            if not args.output:
                parser.exit(2, "plan 与 create 模式需要指定 output 输出目录。\n")
            result = plan_projects(args.source, args.output, template=args.template)
            if args.action == "create":
                result = create_projects(result)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["counts"].get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
