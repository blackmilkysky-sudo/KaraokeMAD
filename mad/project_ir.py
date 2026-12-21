"""Unified Agent-first MAD Timeline IR (utatsumugi.timeline.v1) and atomic editing session."""
from __future__ import annotations

import copy
import datetime
import json
import shutil
import tempfile
from pathlib import Path
from atomic_files import retry_windows_lock, write_json_atomic
from typing import Any

SCHEMA = "utatsumugi.timeline.v1"
COMPAT_SCHEMAS = ("utatsumugi.timeline.v1", "karaokemad.timeline.v1")
DEFAULT_FPS_NUM = 24000
DEFAULT_FPS_DEN = 1001
DEFAULT_FPS = DEFAULT_FPS_NUM / DEFAULT_FPS_DEN
DEFAULT_SAMPLE_RATE = 48000

VALID_EFFECTS = ("cut", "push", "dissolve", "fade_in", "fade_out", "flash")
VALID_MARKER_KINDS = ("lyric", "beat", "cue", "agent")


def fps_of(project: dict[str, Any]) -> float:
    fps = project.get("fps") or {}
    num = float(fps.get("num", DEFAULT_FPS_NUM))
    den = float(fps.get("den", DEFAULT_FPS_DEN))
    return num / den if den > 0 else DEFAULT_FPS


def frames_to_sec(frames: int | float, project: dict[str, Any] | None = None) -> float:
    rate = fps_of(project) if project else DEFAULT_FPS
    return float(frames) / rate


def sec_to_frames(sec: float, project: dict[str, Any] | None = None) -> int:
    rate = fps_of(project) if project else DEFAULT_FPS
    return int(round(float(sec) * rate))


def format_tc(sec: float, fps: float = DEFAULT_FPS) -> str:
    sec = max(0.0, float(sec))
    mins = int(sec // 60)
    rem = sec - mins * 60
    whole_s = int(rem)
    frac = int(round((rem - whole_s) * 100))
    if frac >= 100:
        whole_s += 1
        frac = 0
    if whole_s >= 60:
        mins += 1
        whole_s -= 60
    frame = int(round(sec * fps))
    return f"{mins:02d}:{whole_s:02d}.{frac:02d}  (F{frame})"


def new_empty_project(name: str = "未命名 MAD 工程") -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "name": name,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "fps": {"num": DEFAULT_FPS_NUM, "den": DEFAULT_FPS_DEN},
        "resolution": {"width": 1920, "height": 1080},
        "sample_rate": DEFAULT_SAMPLE_RATE,
        "duration_frames": 0,
        "duration_sec": 0.0,
        "bpm": 120.0,
        "media": {"videos": [], "audios": []},
        "tracks": {
            "video": [
                {"id": "V1", "name": "主视频轨", "locked": False, "muted": False, "clips": []},
            ],
            "audio": [],
        },
        "markers": [],
        "metadata": {
            "source_format": "utatsumugi",
            "library_json": "",
            "lyrics_file": "",
        },
        "agent_log": [],
    }


def _next_id(prefix: str, existing_ids: set[str]) -> str:
    n = 1
    while f"{prefix}{n:03d}" in existing_ids:
        n += 1
    return f"{prefix}{n:03d}"


def normalize_project(data: dict[str, Any], base_dir: Path | None = None) -> dict[str, Any]:
    """Ensure a project dict strictly matches utatsumugi.timeline.v1, upgrading legacy timeline.json if needed."""
    if data.get("schema") not in COMPAT_SCHEMAS and ("cuts" in data or "audio" in data):
        return from_legacy_timeline(data, base_dir=base_dir)

    proj = new_empty_project(str(data.get("name") or "MAD 工程"))
    proj["fps"] = {
        "num": int((data.get("fps") or {}).get("num", DEFAULT_FPS_NUM)),
        "den": int((data.get("fps") or {}).get("den", DEFAULT_FPS_DEN)),
    }
    res = data.get("resolution") or {}
    proj["resolution"] = {
        "width": int(res.get("width", 1920)),
        "height": int(res.get("height", 1080)),
    }
    proj["sample_rate"] = int(data.get("sample_rate", DEFAULT_SAMPLE_RATE))
    proj["bpm"] = float(data.get("bpm", 120.0))

    media = data.get("media") or {}
    videos = []
    for i, v in enumerate(media.get("videos") or []):
        vid = str(v.get("id") or f"v{i + 1}")
        videos.append(
            {
                "id": vid,
                "path": str(v.get("path") or ""),
                "original": str(v.get("original") or v.get("path") or ""),
                "fps": float(v.get("fps") or fps_of(proj)),
                "width": int(v.get("width") or proj["resolution"]["width"]),
                "height": int(v.get("height") or proj["resolution"]["height"]),
                "duration_frames": int(v.get("duration_frames") or 0),
                "shots_json": str(v.get("shots_json") or ""),
            }
        )
    audios = []
    for i, a in enumerate(media.get("audios") or []):
        audios.append(
            {
                "id": str(a.get("id") or f"m_a{i + 1}"),
                "path": str(a.get("path") or ""),
                "original": str(a.get("original") or a.get("path") or ""),
                "sample_rate": int(a.get("sample_rate") or proj["sample_rate"]),
                "channels": int(a.get("channels") or 2),
                "duration_sec": float(a.get("duration_sec") or 0.0),
            }
        )
    proj["media"] = {"videos": videos, "audios": audios}

    raw_tracks = data.get("tracks") or {}
    raw_vtracks = raw_tracks.get("video") or [{"id": "V1", "name": "主视频轨", "clips": []}]
    vtracks = []
    seen_clip_ids: set[str] = set()
    for t_idx, vt in enumerate(raw_vtracks):
        clips = []
        for c in vt.get("clips") or []:
            cid = str(c.get("id") or "")
            if not cid or cid in seen_clip_ids:
                cid = _next_id("c", seen_clip_ids)
            seen_clip_ids.add(cid)
            src_idx = int(c.get("source", 0))
            media_id = str(c.get("media_id") or (videos[src_idx]["id"] if 0 <= src_idx < len(videos) else "v1"))
            clips.append(
                {
                    "id": cid,
                    "shot": str(c.get("shot") or "custom"),
                    "source": src_idx,
                    "media_id": media_id,
                    "start": int(c.get("start", 0)),
                    "length": max(1, int(c.get("length", 1))),
                    "frame": max(0, int(c.get("frame", 0))),
                    "effect": str(c.get("effect") or "cut"),
                    "effect_params": dict(c.get("effect_params") or {}),
                    "transition_in": max(0, int(c.get("transition_in", 0))),
                    "transition_out": max(0, int(c.get("transition_out", 0))),
                    "scale": float(c.get("scale", 100.0)),
                    "opacity": float(c.get("opacity", 1.0)),
                    "speed": float(c.get("speed", 1.0)),
                    "lyric": str(c.get("lyric") or ""),
                    "note": str(c.get("note") or ""),
                    "locked": bool(c.get("locked", False)),
                }
            )
        vtracks.append(
            {
                "id": str(vt.get("id") or f"V{t_idx + 1}"),
                "name": str(vt.get("name") or f"视频轨 {t_idx + 1}"),
                "locked": bool(vt.get("locked", False)),
                "muted": bool(vt.get("muted", False)),
                "clips": clips,
            }
        )

    atracks = []
    seen_audio_ids: set[str] = set()
    for a_idx, at in enumerate(raw_tracks.get("audio") or []):
        aid = str(at.get("id") or f"A{a_idx + 1}")
        if aid in seen_audio_ids:
            aid = _next_id("A", seen_audio_ids)
        seen_audio_ids.add(aid)
        atracks.append(
            {
                "id": aid,
                "name": str(at.get("name") or f"音轨 {a_idx + 1}"),
                "role": str(at.get("role") or ("main" if a_idx == 0 else "aux")),
                "path": str(at.get("path") or ""),
                "original": str(at.get("original") or at.get("path") or ""),
                "offset_sec": round(float(at.get("offset_sec", 0.0)), 4),
                "source_in_sec": round(max(0.0, float(at.get("source_in_sec", 0.0))), 4),
                "duration_sec": round(max(0.0, float(at.get("duration_sec", 0.0))), 4),
                "gain_db": round(float(at.get("gain_db", 0.0)), 2),
                "mute": bool(at.get("mute", False)),
                "solo": bool(at.get("solo", False)),
                "lufs": at.get("lufs"),
                "true_peak_dbtp": at.get("true_peak_dbtp"),
                "sync_confidence": at.get("sync_confidence"),
            }
        )

    proj["tracks"] = {"video": vtracks, "audio": atracks}

    markers = []
    seen_mids: set[str] = set()
    for m in data.get("markers") or []:
        if isinstance(m, (list, tuple)) and len(m) >= 2:
            mid = _next_id("m", seen_mids)
            seen_mids.add(mid)
            markers.append(
                {
                    "id": mid,
                    "time": round(float(m[0]), 3),
                    "duration": 0.0,
                    "name": str(m[1]),
                    "kind": "lyric",
                    "color": "blue",
                }
            )
        elif isinstance(m, dict):
            mid = str(m.get("id") or "")
            if not mid or mid in seen_mids:
                mid = _next_id("m", seen_mids)
            seen_mids.add(mid)
            markers.append(
                {
                    "id": mid,
                    "time": round(max(0.0, float(m.get("time", 0.0))), 3),
                    "duration": round(max(0.0, float(m.get("duration", 0.0))), 3),
                    "name": str(m.get("name") or ""),
                    "kind": str(m.get("kind") or "cue"),
                    "color": str(m.get("color") or "blue"),
                }
            )
    markers.sort(key=lambda item: item["time"])
    proj["markers"] = markers

    meta = dict(data.get("metadata") or {})
    meta.setdefault("source_format", "utatsumugi")
    meta.setdefault("library_json", "")
    meta.setdefault("lyrics_file", "")
    proj["metadata"] = meta
    proj["agent_log"] = list(data.get("agent_log") or [])[-50:]

    _recalc_duration(proj, explicit_sec=data.get("duration_sec"))
    return proj


def from_legacy_timeline(plan: dict[str, Any], base_dir: Path | None = None) -> dict[str, Any]:
    """Upgrade a legacy workflow.py timeline.json dict to karaokemad.timeline.v1."""
    name = base_dir.name if base_dir else "MAD 工程"
    proj = new_empty_project(name=name)
    proj["bpm"] = float(plan.get("bpm", 120.0))
    dur_sec = float(plan.get("duration", 0.0))

    sources = plan.get("sources") or []
    videos = []
    for i, src in enumerate(sources):
        vpath = str(src.get("path") or "")
        shots_json = str(Path(vpath).with_suffix(".json")) if vpath and Path(vpath).with_suffix(".json").is_file() else ""
        videos.append(
            {
                "id": f"v{i + 1}",
                "path": vpath,
                "original": str(src.get("original") or vpath),
                "fps": DEFAULT_FPS,
                "width": 1920,
                "height": 1080,
                "duration_frames": 0,
                "shots_json": shots_json,
            }
        )

    audio_path = str(plan.get("audio") or "")
    audios = []
    audio_tracks = []
    if audio_path:
        audios.append(
            {
                "id": "m_a1",
                "path": audio_path,
                "original": audio_path,
                "sample_rate": DEFAULT_SAMPLE_RATE,
                "channels": 2,
                "duration_sec": dur_sec,
            }
        )
        audio_tracks.append(
            {
                "id": "A1",
                "name": "主音轨",
                "role": "main",
                "path": audio_path,
                "original": audio_path,
                "offset_sec": 0.0,
                "source_in_sec": 0.0,
                "duration_sec": dur_sec,
                "gain_db": 0.0,
                "mute": False,
                "solo": False,
                "lufs": None,
                "true_peak_dbtp": None,
                "sync_confidence": None,
            }
        )

    proj["media"] = {"videos": videos, "audios": audios}

    clips = []
    for i, c in enumerate(plan.get("cuts") or [], 1):
        src_idx = int(c.get("source", 0))
        clips.append(
            {
                "id": f"c{i:03d}",
                "shot": str(c.get("shot") or f"{src_idx + 1}-1"),
                "source": src_idx,
                "media_id": videos[src_idx]["id"] if 0 <= src_idx < len(videos) else "v1",
                "start": int(c.get("start", 0)),
                "length": max(1, int(c.get("length", 1))),
                "frame": max(0, int(c.get("frame", 0))),
                "effect": str(c.get("effect") or "cut"),
                "effect_params": {},
                "transition_in": 0,
                "transition_out": 0,
                "scale": 100.0,
                "opacity": 1.0,
                "speed": 1.0,
                "lyric": str(c.get("lyric") or ""),
                "note": "",
                "locked": False,
            }
        )

    proj["tracks"] = {
        "video": [{"id": "V1", "name": "主视频轨", "locked": False, "muted": False, "clips": clips}],
        "audio": audio_tracks,
    }

    markers = []
    for i, m in enumerate(plan.get("marks") or [], 1):
        if isinstance(m, (list, tuple)) and len(m) >= 2:
            markers.append(
                {
                    "id": f"m{i:03d}",
                    "time": round(float(m[0]), 3),
                    "duration": 0.0,
                    "name": str(m[1]),
                    "kind": "lyric",
                    "color": "blue",
                }
            )
    proj["markers"] = sorted(markers, key=lambda x: x["time"])

    # Auto-locate sibling library.json if present
    lib_json = ""
    if base_dir:
        for cand in (base_dir / "library.json", base_dir.parent / "library.json"):
            if cand.is_file():
                lib_json = str(cand.resolve())
                break
    proj["metadata"] = {
        "source_format": "legacy_timeline",
        "library_json": lib_json,
        "lyrics_file": "",
    }
    _recalc_duration(proj, explicit_sec=dur_sec)
    return proj


def to_legacy_timeline(project: dict[str, Any]) -> dict[str, Any]:
    """Convert karaokemad.timeline.v1 back into legacy workflow.py timeline.json structure."""
    audio_tracks = project["tracks"].get("audio") or []
    main_audio = audio_tracks[0]["path"] if audio_tracks else ""
    vclips = project["tracks"]["video"][0]["clips"] if project["tracks"].get("video") else []
    cuts = []
    for i, c in enumerate(vclips, 1):
        cuts.append(
            {
                "id": i,
                "shot": c.get("shot", "custom"),
                "start": int(c["start"]),
                "length": int(c["length"]),
                "source": int(c.get("source", 0)),
                "frame": int(c["frame"]),
                "lyric": c.get("lyric", ""),
                "effect": c.get("effect", "cut"),
            }
        )
    sources = [{"path": v["path"], "original": v.get("original", v["path"])} for v in project["media"].get("videos") or []]
    marks = [[round(float(m["time"]), 3), str(m["name"])] for m in project.get("markers") or []]
    return {
        "audio": main_audio,
        "duration": round(float(project.get("duration_sec", 0.0)), 4),
        "bpm": float(project.get("bpm", 120.0)),
        "sources": sources,
        "marks": marks,
        "cuts": cuts,
    }


def _recalc_duration(project: dict[str, Any], explicit_sec: float | None = None) -> None:
    rate = fps_of(project)
    max_frame = 0
    for vt in project["tracks"].get("video") or []:
        for c in vt.get("clips") or []:
            end = int(c["start"]) + int(c["length"])
            if end > max_frame:
                max_frame = end
    max_audio_sec = 0.0
    for at in project["tracks"].get("audio") or []:
        end_s = max(0.0, float(at.get("offset_sec", 0.0))) + max(
            0.0, float(at.get("duration_sec", 0.0)) - float(at.get("source_in_sec", 0.0))
        )
        if end_s > max_audio_sec:
            max_audio_sec = end_s
    sec = max(max_frame / rate if max_frame else 0.0, max_audio_sec, float(explicit_sec or 0.0))
    project["duration_sec"] = round(sec, 4)
    project["duration_frames"] = max(max_frame, int(round(sec * rate)))


def load_shot_library(project: dict[str, Any], project_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load available shot catalog from library.json or per-source *.json scan caches."""
    candidates: list[Path] = []
    meta_lib = (project.get("metadata") or {}).get("library_json")
    if meta_lib:
        candidates.append(Path(meta_lib))
    if project_path:
        candidates.append(project_path.parent / "library.json")
        candidates.append(project_path.parent.parent / "library.json")

    for cand in candidates:
        if cand.is_file():
            try:
                raw = json.loads(cand.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("shots"), dict):
                    import shot_vision
                    return shot_vision.review_library(raw["shots"],(project.get("metadata") or {}).get('vision') or {})
            except (OSError, ValueError):
                pass

    # Reconstruct directly from per-source scan json caches
    shots: dict[str, dict[str, Any]] = {}
    for idx, v in enumerate(project.get("media", {}).get("videos") or []):
        vpath = Path(v.get("path") or "")
        sjson = Path(v.get("shots_json") or vpath.with_suffix(".json"))
        if sjson.is_file():
            try:
                arr = json.loads(sjson.read_text(encoding="utf-8-sig"))
                for k, s in enumerate(arr, 1):
                    shots[f"{idx + 1}-{k}"] = {**s, "source": idx}
            except (OSError, ValueError):
                pass
    import shot_vision
    return shot_vision.review_library(shots,(project.get("metadata") or {}).get('vision') or {})


class TimelineSession:
    """Stateful, undoable, Agent-accessible editing session backed by mad_project.json."""

    MAX_HISTORY = 80

    def __init__(self, project: dict[str, Any] | None = None, path: Path | None = None) -> None:
        self.project: dict[str, Any] = normalize_project(project or new_empty_project(), base_dir=path.parent if path else None)
        self.path: Path | None = path.resolve() if path else None
        self._undo: list[dict[str, Any]] = []
        self._redo: list[dict[str, Any]] = []
        self._dirty: bool = False
        self._disk_mtime_ns: int = self._stat_mtime_ns()
        self._legacy_stamp = self._companion_stamp()

    @classmethod
    def load(cls, path: str | Path) -> "TimelineSession":
        p = Path(path).resolve(strict=True)
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        sess = cls(normalize_project(raw, base_dir=p.parent), path=p)
        sess._dirty = False
        sess._disk_mtime_ns = sess._stat_mtime_ns()
        return sess

    def _stat_mtime_ns(self) -> int:
        if not self.path or not self.path.is_file():
            return 0
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return 0

    def has_external_change(self) -> bool:
        if not self.path or not self.path.is_file():
            return False
        now = self._stat_mtime_ns()
        return now > 0 and now != self._disk_mtime_ns

    def _companion_stamp(self) -> tuple[int, int] | None:
        if self.path is None:
            return None
        try:
            stat = self.path.with_name("timeline.json").stat()
        except FileNotFoundError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def compare_with_disk(self) -> dict[str, Any]:
        """Read the saved file through the same loader as a later reopen."""
        if not self.path:
            raise ValueError("请先保存工程。")
        if __package__:
            from .project_compare import compare_projects
        else:
            from project_compare import compare_projects
        return compare_projects(self.project, TimelineSession.load(self.path).project)

    def reload_from_disk(self) -> None:
        if not self.path or not self.path.is_file():
            raise FileNotFoundError("当前工程尚未绑定磁盘文件。")
        raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        self._snapshot()
        self.project = normalize_project(raw, base_dir=self.path.parent)
        self._dirty = False
        self._disk_mtime_ns = self._stat_mtime_ns()
        self._legacy_stamp = self._companion_stamp()

    @property
    def dirty(self) -> bool:
        return self._dirty

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def fps(self) -> float:
        return fps_of(self.project)

    @property
    def video_clips(self) -> list[dict[str, Any]]:
        return self.project["tracks"]["video"][0]["clips"]

    @property
    def audio_tracks(self) -> list[dict[str, Any]]:
        return self.project["tracks"]["audio"]

    @property
    def markers(self) -> list[dict[str, Any]]:
        return self.project["markers"]

    def _snapshot(self) -> None:
        self._undo.append(copy.deepcopy(self.project))
        if len(self._undo) > self.MAX_HISTORY:
            self._undo.pop(0)
        self._redo.clear()

    def replace_cue_shots(self, library, replacements):
        track = self.project['tracks']['video'][0]
        edits = []
        for cid, key in replacements.items():
            _, clip = self.find_clip(cid)
            shot = library[key]
            source = self.project['media']['videos'][shot['source']]
            length = clip['length']
            if (track.get('locked') or clip.get('locked') or clip.get('speed',1) != 1
                    or shot.get('vision',{}).get('skip') or shot['end']-shot['start'] < length
                    or abs((source.get('fps') or self.fps)-self.fps) > .001):
                raise ValueError(f'{cid} 无法使用镜头 {key}，请检查锁定、帧率和长度')
            edits.append((clip,dict(shot=key,source=shot['source'],media_id=source['id'],
                                   frame=(shot['start']+shot['end']-length)//2,note='意象复核换镜 '+key)))
        if edits:
            self._snapshot()
            for clip, changes in edits:
                clip.update(changes)
            self._dirty=True

    def review_shots(self, library, updates):
        import shot_vision
        meta=self.project['metadata']
        options=meta.get('vision') or {}
        updated=shot_vision.merge_reviews(options,library,updates)
        if updates and options!=updated:
            self._snapshot()
            meta['vision']=updated
            self._dirty=True
        return shot_vision.review_library(library,updated)

    def undo(self) -> bool:
        if not self._undo:
            return False
        self._redo.append(copy.deepcopy(self.project))
        self.project = self._undo.pop()
        self._dirty = True
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        self._undo.append(copy.deepcopy(self.project))
        self.project = self._redo.pop()
        self._dirty = True
        return True

    @classmethod
    def save_import(cls, imported: dict[str, Any], directory: Path) -> "TimelineSession":
        """Never overwrite another open project while importing an NLE file."""
        target = directory / "mad_project.json"
        if target.exists() or (directory / "timeline.json").exists():
            directory = Path(tempfile.mkdtemp(prefix="mad_import_", dir=directory))
            target = directory / "mad_project.json"
        session = cls(imported, path=target)
        session.save(target)
        return session

    def save(self, path: str | Path | None = None, also_write_legacy: bool = False) -> Path:
        target = Path(path).resolve() if path else self.path
        if target is None:
            raise ValueError("请指定工程保存路径。")
        if target == self.path and self._stat_mtime_ns() != self._disk_mtime_ns:
            raise FileExistsError("磁盘工程已更改或移走，请核对磁盘版本或另存到新目录。")
        legacy = target.with_name("timeline.json")
        if also_write_legacy:
            if (self.path and self.path.parent == target.parent
                    and self._legacy_stamp != self._companion_stamp()):
                raise FileExistsError("兼容文件 timeline.json 已被外部更改，请另存到新目录。")
            if target == legacy:
                target = target.with_name("mad_project.json")
                if target.exists():
                    raise FileExistsError("已有 mad_project.json，请将旧工程另存到新目录。")
            elif legacy.exists() and (self.path is None or self.path.parent != target.parent):
                raise FileExistsError("所选目录已有 timeline.json，请另存到新目录。")
            if legacy.is_symlink() or (legacy.exists() and target.exists() and legacy.samefile(target)):
                raise FileExistsError("工程文件与兼容文件路径冲突，请另存到新目录。")

        snapshot = copy.deepcopy(self.project)
        snapshot["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        _recalc_duration(snapshot)
        if also_write_legacy:
            self._save_pair(target, snapshot, legacy)
        else:
            write_json_atomic(target, snapshot)

        changed_folder = self.path is None or self.path.parent != target.parent
        self.project = snapshot
        self.path = target
        if also_write_legacy or changed_folder:
            self._legacy_stamp = self._companion_stamp()
        self._dirty = False
        self._disk_mtime_ns = self._stat_mtime_ns()

        return target

    def _save_pair(self, target: Path, snapshot: dict[str, Any], legacy: Path) -> None:
        """Commit the main project last. Roll back the companion on a failed replace."""
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = None
        keep_backup = False
        try:
            if legacy.exists():
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False, suffix=".bak") as stream:
                    backup = Path(stream.name)
                shutil.copy2(legacy, backup)
            write_json_atomic(legacy, to_legacy_timeline(snapshot))
            try:
                write_json_atomic(target, snapshot)
            except BaseException:
                if backup is not None:
                    try:
                        retry_windows_lock(backup.replace, legacy)
                    except OSError as exc:
                        keep_backup = True
                        raise OSError(f"兼容文件回滚失败，原件已保留在 {backup}") from exc
                else:
                    retry_windows_lock(legacy.unlink, missing_ok=True)
                raise
        finally:
            if backup is not None and not keep_backup:
                retry_windows_lock(backup.unlink, missing_ok=True)

    # --- Helpers ---
    def find_clip(self, clip_id: str) -> tuple[int, dict[str, Any]]:
        for idx, c in enumerate(self.video_clips):
            if c["id"] == clip_id:
                return idx, c
        raise KeyError(f"找不到视频片段 {clip_id}")

    def clip_at_frame(self, frame: int) -> tuple[int, dict[str, Any]] | tuple[None, None]:
        for idx, c in enumerate(self.video_clips):
            if c["start"] <= frame < c["start"] + c["length"]:
                return idx, c
        return None, None

    def find_audio_track(self, track_id: str) -> tuple[int, dict[str, Any]]:
        for idx, tr in enumerate(self.audio_tracks):
            if tr["id"] == track_id:
                return idx, tr
        raise KeyError(f"找不到音轨 {track_id}")

    def _reflow_video_starts(self) -> None:
        cursor = 0
        for c in self.video_clips:
            c["start"] = cursor
            cursor += int(c["length"])
        _recalc_duration(self.project)

    def _record_log(self, op_name: str, detail: str) -> None:
        log = self.project.setdefault("agent_log", [])
        log.append(
            {
                "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "op": op_name,
                "detail": detail,
            }
        )
        if len(log) > 50:
            del log[:-50]

    # --- Atomic Editing Operations (shared by GUI & Agent CLI) ---
    def apply_op(self, op: dict[str, Any]) -> dict[str, Any]:
        kind = str(op.get("op") or "").strip()
        if not kind:
            raise ValueError("缺少操作字段 op。")

        handlers = {
            "split_clip": self._op_split_clip,
            "trim_clip": self._op_trim_clip,
            "slip_clip": self._op_slip_clip,
            "replace_shot": self._op_replace_shot,
            "delete_clip": self._op_delete_clip,
            "insert_clip": self._op_insert_clip,
            "move_clip": self._op_move_clip,
            "swap_clips": self._op_swap_clips,
            "set_clip_props": self._op_set_clip_props,
            "set_source_scale": self._op_set_source_scale,
            "add_marker": self._op_add_marker,
            "update_marker": self._op_update_marker,
            "delete_marker": self._op_delete_marker,
            "add_audio_track": self._op_add_audio_track,
            "update_audio_track": self._op_update_audio_track,
            "delete_audio_track": self._op_delete_audio_track,
            "align_audio": self._op_align_audio,
            "match_loudness": self._op_match_loudness,
        }
        fn = handlers.get(kind)
        if fn is None:
            raise ValueError(f"不支持的编辑操作：{kind}")

        self._snapshot()
        try:
            result = fn(op)
        except Exception:
            self.project = self._undo.pop()
            raise
        self._dirty = True
        self._record_log(kind, result.get("summary", kind))
        return result

    def apply_ops(self, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results = []
        for item in ops:
            results.append(self.apply_op(item))
        return results

    def _op_split_clip(self, op: dict[str, Any]) -> dict[str, Any]:
        at_frame = int(op["at_frame"])
        if op.get("clip_id"):
            idx, clip = self.find_clip(str(op["clip_id"]))
        else:
            idx, clip = self.clip_at_frame(at_frame)
            if clip is None:
                raise ValueError(f"第 {at_frame} 帧处没有可切割的片段。")
        rel = at_frame - int(clip["start"])
        if rel <= 1 or rel >= int(clip["length"]) - 1:
            raise ValueError("切割点过于接近片段边缘，请至少保留 2 帧。")

        existing = {c["id"] for c in self.video_clips}
        new_id = _next_id("c", existing)
        right = copy.deepcopy(clip)
        right["id"] = new_id
        right["start"] = at_frame
        right["length"] = int(clip["length"]) - rel
        right["frame"] = int(clip["frame"]) + rel
        right["effect"] = "cut"
        clip["length"] = rel
        self.video_clips.insert(idx + 1, right)
        self._reflow_video_starts()
        return {"ok": True, "left_id": clip["id"], "right_id": new_id, "summary": f"在 F{at_frame} 切割 {clip['id']} -> {new_id}"}

    def _op_trim_clip(self, op: dict[str, Any]) -> dict[str, Any]:
        idx, clip = self.find_clip(str(op["clip_id"]))
        delta_in = int(op.get("delta_in", 0))
        delta_out = int(op.get("delta_out", 0))
        ripple = bool(op.get("ripple", True))
        new_len = int(clip["length"]) - delta_in + delta_out
        if new_len < 4:
            raise ValueError("修剪后片段长度不能少于 4 帧。")
        new_frame = max(0, int(clip["frame"]) + delta_in)
        clip["frame"] = new_frame
        clip["length"] = new_len

        if not ripple:
            # Compensate adjacent clip so total timeline duration stays pinned
            if delta_out != 0 and idx + 1 < len(self.video_clips):
                nxt = self.video_clips[idx + 1]
                nxt_len = int(nxt["length"]) - delta_out
                if nxt_len < 4:
                    raise ValueError("相邻片段长度不足，无法非波纹修剪。")
                nxt["length"] = nxt_len
                nxt["frame"] = max(0, int(nxt["frame"]) + delta_out)
            elif delta_in != 0 and idx > 0:
                prv = self.video_clips[idx - 1]
                prv_len = int(prv["length"]) + delta_in
                if prv_len < 4:
                    raise ValueError("前一片段长度不足，无法非波纹修剪。")
                prv["length"] = prv_len
        self._reflow_video_starts()
        return {"ok": True, "clip_id": clip["id"], "length": clip["length"], "summary": f"修剪 {clip['id']} -> {clip['length']} 帧"}

    def _op_slip_clip(self, op: dict[str, Any]) -> dict[str, Any]:
        _, clip = self.find_clip(str(op["clip_id"]))
        delta = int(op.get("delta_frame", 0))
        clip["frame"] = max(0, int(clip["frame"]) + delta)
        return {"ok": True, "clip_id": clip["id"], "frame": clip["frame"], "summary": f"滑移 {clip['id']} 源入点 -> F{clip['frame']}"}

    def _op_replace_shot(self, op: dict[str, Any]) -> dict[str, Any]:
        _, clip = self.find_clip(str(op["clip_id"]))
        shot_key = op.get("shot")
        if shot_key:
            lib = load_shot_library(self.project, self.path)
            if shot_key not in lib:
                raise KeyError(f"镜头库中找不到镜头 {shot_key}")
            s = lib[shot_key]
            need = int(clip["length"])
            span = int(s["end"]) - int(s["start"])
            clip["shot"] = str(shot_key)
            clip["source"] = int(s["source"])
            videos = self.project["media"]["videos"]
            if 0 <= clip["source"] < len(videos):
                clip["media_id"] = videos[clip["source"]]["id"]
            if "frame" in op and op["frame"] is not None:
                clip["frame"] = max(0, int(op["frame"]))
            else:
                clip["frame"] = max(int(s["start"]), (int(s["start"]) + int(s["end"]) - min(need, span)) // 2)
        else:
            if "source" in op and op["source"] is not None:
                src_idx = int(op["source"])
                videos = self.project["media"]["videos"]
                if not (0 <= src_idx < len(videos)):
                    raise IndexError(f"视频源索引越界：{src_idx}")
                clip["source"] = src_idx
                clip["media_id"] = videos[src_idx]["id"]
            if "frame" in op and op["frame"] is not None:
                clip["frame"] = max(0, int(op["frame"]))
            clip["shot"] = str(op.get("shot_label") or "custom")
        return {"ok": True, "clip_id": clip["id"], "shot": clip["shot"], "frame": clip["frame"], "summary": f"替换 {clip['id']} 为镜头 {clip['shot']}"}

    def _op_delete_clip(self, op: dict[str, Any]) -> dict[str, Any]:
        idx, clip = self.find_clip(str(op["clip_id"]))
        if len(self.video_clips) <= 1:
            raise ValueError("至少需要保留 1 个视频片段。")
        removed_len = int(clip["length"])
        self.video_clips.pop(idx)
        if op.get("extend_neighbor", False):
            neighbor = self.video_clips[max(0, idx - 1)]
            neighbor["length"] = int(neighbor["length"]) + removed_len
        self._reflow_video_starts()
        return {"ok": True, "deleted": clip["id"], "summary": f"删除片段 {clip['id']}"}

    def _op_insert_clip(self, op: dict[str, Any]) -> dict[str, Any]:
        videos = self.project["media"]["videos"]
        if not videos:
            raise ValueError("工程中尚无视频素材。")
        src_idx = int(op.get("source", 0))
        if not (0 <= src_idx < len(videos)):
            raise IndexError(f"视频源索引越界：{src_idx}")
        existing = {c["id"] for c in self.video_clips}
        new_id = _next_id("c", existing)
        clip = {
            "id": new_id,
            "shot": str(op.get("shot") or "custom"),
            "source": src_idx,
            "media_id": videos[src_idx]["id"],
            "start": 0,
            "length": max(4, int(op.get("length", 48))),
            "frame": max(0, int(op.get("frame", 0))),
            "effect": str(op.get("effect") or "cut"),
            "effect_params": dict(op.get("effect_params") or {}),
            "transition_in": max(0, int(op.get("transition_in", 0))),
            "transition_out": max(0, int(op.get("transition_out", 0))),
            "scale": float(op.get("scale", 100.0)),
            "opacity": float(op.get("opacity", 1.0)),
            "speed": float(op.get("speed", 1.0)),
            "lyric": str(op.get("lyric") or ""),
            "note": str(op.get("note") or ""),
            "locked": False,
        }
        index = op.get("index")
        if index is None or int(index) >= len(self.video_clips):
            self.video_clips.append(clip)
        else:
            self.video_clips.insert(max(0, int(index)), clip)
        self._reflow_video_starts()
        return {"ok": True, "clip_id": new_id, "summary": f"插入片段 {new_id}"}

    def _op_move_clip(self, op: dict[str, Any]) -> dict[str, Any]:
        idx, clip = self.find_clip(str(op["clip_id"]))
        target = max(0, min(len(self.video_clips) - 1, int(op["target_index"])))
        self.video_clips.pop(idx)
        self.video_clips.insert(target, clip)
        self._reflow_video_starts()
        return {"ok": True, "clip_id": clip["id"], "index": target, "summary": f"移动 {clip['id']} 到位置 #{target + 1}"}

    def _op_swap_clips(self, op: dict[str, Any]) -> dict[str, Any]:
        ia, ca = self.find_clip(str(op["clip_a"]))
        ib, cb = self.find_clip(str(op["clip_b"]))
        self.video_clips[ia], self.video_clips[ib] = cb, ca
        self._reflow_video_starts()
        return {"ok": True, "summary": f"交换片段 {ca['id']} 与 {cb['id']}"}

    def source_scale_targets(self, clip_id: str) -> list[dict[str, Any]]:
        _, ref = self.find_clip(clip_id)
        if self.project["tracks"]["video"][0].get("locked"):
            return []
        return [c for c in self.video_clips
                if c["source"] == ref["source"] and not c.get("locked")]

    def _op_set_source_scale(self, op: dict[str, Any]) -> dict[str, Any]:
        scale = float(op["scale"])
        if not 10 <= scale <= 400:
            raise ValueError("缩放范围为 10% 到 400%")
        targets = self.source_scale_targets(str(op["clip_id"]))
        if not targets:
            raise ValueError("没有可调整的未锁定片段")
        for clip in targets:
            clip["scale"] = scale
        return {"ok": True, "summary": f"同一素材的 {len(targets)} 段已设为 {scale:g}%"}

    def _op_set_clip_props(self, op: dict[str, Any]) -> dict[str, Any]:
        _, clip = self.find_clip(str(op["clip_id"]))
        for key in ("effect", "transition_in", "transition_out", "scale", "opacity", "speed", "lyric", "note", "locked"):
            if key in op and op[key] is not None:
                if key in ("transition_in", "transition_out"):
                    clip[key] = max(0, int(op[key]))
                elif key in ("scale", "opacity", "speed"):
                    clip[key] = float(op[key])
                elif key == "locked":
                    clip[key] = bool(op[key])
                else:
                    clip[key] = str(op[key])
        if "effect_params" in op and isinstance(op["effect_params"], dict):
            clip["effect_params"] = dict(op["effect_params"])
        return {"ok": True, "clip_id": clip["id"], "summary": f"更新片段 {clip['id']} 属性"}

    def _op_add_marker(self, op: dict[str, Any]) -> dict[str, Any]:
        existing = {m["id"] for m in self.markers}
        mid = _next_id("m", existing)
        marker = {
            "id": mid,
            "time": round(max(0.0, float(op["time"])), 3),
            "duration": round(max(0.0, float(op.get("duration", 0.0))), 3),
            "name": str(op.get("name") or ""),
            "kind": str(op.get("kind") or "cue"),
            "color": str(op.get("color") or "blue"),
        }
        self.markers.append(marker)
        self.markers.sort(key=lambda x: x["time"])
        return {"ok": True, "marker_id": mid, "summary": f"新增标记 {mid} @ {marker['time']:.2f}s"}

    def _op_update_marker(self, op: dict[str, Any]) -> dict[str, Any]:
        mid = str(op["marker_id"])
        target = next((m for m in self.markers if m["id"] == mid), None)
        if target is None:
            raise KeyError(f"找不到标记 {mid}")
        if "time" in op and op["time"] is not None:
            target["time"] = round(max(0.0, float(op["time"])), 3)
        if "duration" in op and op["duration"] is not None:
            target["duration"] = round(max(0.0, float(op["duration"])), 3)
        for key in ("name", "kind", "color"):
            if key in op and op[key] is not None:
                target[key] = str(op[key])
        self.markers.sort(key=lambda x: x["time"])
        return {"ok": True, "marker_id": mid, "summary": f"更新标记 {mid}"}

    def _op_delete_marker(self, op: dict[str, Any]) -> dict[str, Any]:
        mid = str(op["marker_id"])
        before = len(self.markers)
        self.project["markers"] = [m for m in self.markers if m["id"] != mid]
        if len(self.markers) == before:
            raise KeyError(f"找不到标记 {mid}")
        return {"ok": True, "deleted": mid, "summary": f"删除标记 {mid}"}

    def _op_add_audio_track(self, op: dict[str, Any]) -> dict[str, Any]:
        import audio_tools

        path = str(Path(op["path"]).resolve(strict=True))
        info = audio_tools.probe_audio_info(path)
        existing = {a["id"] for a in self.audio_tracks}
        aid = str(op.get("track_id") or "")
        if not aid or aid in existing:
            aid = f"A{len(self.audio_tracks) + 1}"
            while aid in existing:
                aid = _next_id("A", existing)
        track = {
            "id": aid,
            "name": str(op.get("name") or Path(path).stem),
            "role": str(op.get("role") or ("main" if not self.audio_tracks else "aux")),
            "path": path,
            "original": path,
            "offset_sec": round(float(op.get("offset_sec", 0.0)), 4),
            "source_in_sec": round(max(0.0, float(op.get("source_in_sec", 0.0))), 4),
            "duration_sec": info["duration_sec"],
            "gain_db": round(float(op.get("gain_db", 0.0)), 2),
            "mute": bool(op.get("mute", False)),
            "solo": bool(op.get("solo", False)),
            "lufs": None,
            "true_peak_dbtp": None,
            "sync_confidence": None,
        }
        self.audio_tracks.append(track)
        self.project["media"]["audios"].append(
            {
                "id": f"m_{aid.lower()}",
                "path": path,
                "original": path,
                "sample_rate": info["sample_rate"],
                "channels": info["channels"],
                "duration_sec": info["duration_sec"],
            }
        )
        _recalc_duration(self.project)
        return {"ok": True, "track_id": aid, "summary": f"添加音轨 {aid} ({track['name']})"}

    def _op_update_audio_track(self, op: dict[str, Any]) -> dict[str, Any]:
        _, tr = self.find_audio_track(str(op["track_id"]))
        for key in ("name", "role", "path"):
            if key in op and op[key] is not None:
                tr[key] = str(op[key])
        if "offset_sec" in op and op["offset_sec"] is not None:
            tr["offset_sec"] = round(float(op["offset_sec"]), 4)
        if "source_in_sec" in op and op["source_in_sec"] is not None:
            tr["source_in_sec"] = round(max(0.0, float(op["source_in_sec"])), 4)
        if "gain_db" in op and op["gain_db"] is not None:
            tr["gain_db"] = round(max(-48.0, min(24.0, float(op["gain_db"]))), 2)
        if "mute" in op and op["mute"] is not None:
            tr["mute"] = bool(op["mute"])
        if "solo" in op and op["solo"] is not None:
            tr["solo"] = bool(op["solo"])
        _recalc_duration(self.project)
        return {"ok": True, "track_id": tr["id"], "summary": f"更新音轨 {tr['id']}"}

    def _op_delete_audio_track(self, op: dict[str, Any]) -> dict[str, Any]:
        idx, tr = self.find_audio_track(str(op["track_id"]))
        self.audio_tracks.pop(idx)
        _recalc_duration(self.project)
        return {"ok": True, "deleted": tr["id"], "summary": f"移除音轨 {tr['id']}"}

    def _op_align_audio(self, op: dict[str, Any]) -> dict[str, Any]:
        import audio_tools

        _, ref = self.find_audio_track(str(op.get("ref_track_id") or "A1"))
        _, tgt = self.find_audio_track(str(op["target_track_id"]))
        res = audio_tools.align_audio_offset(
            ref["path"],
            tgt["path"],
            max_offset_sec=float(op.get("max_offset_sec", 12.0)),
        )
        tgt["offset_sec"] = round(float(ref.get("offset_sec", 0.0)) + res["offset_sec"], 4)
        tgt["sync_confidence"] = res["confidence"]
        _recalc_duration(self.project)
        return {"ok": True, **res, "summary": f"波形对齐 {tgt['id']} -> {tgt['offset_sec']:+.4f}s (置信度 {res['confidence']:.2f})"}

    def _op_match_loudness(self, op: dict[str, Any]) -> dict[str, Any]:
        import audio_tools

        _, tgt = self.find_audio_track(str(op["target_track_id"]))
        tgt_m = audio_tools.measure_loudness(tgt["path"])
        tgt["lufs"] = tgt_m["lufs"]
        tgt["true_peak_dbtp"] = tgt_m["true_peak_dbtp"]

        ref_lufs = op.get("target_lufs")
        if ref_lufs is None and op.get("ref_track_id"):
            _, ref = self.find_audio_track(str(op["ref_track_id"]))
            ref_m = audio_tools.measure_loudness(ref["path"])
            ref["lufs"] = ref_m["lufs"]
            ref["true_peak_dbtp"] = ref_m["true_peak_dbtp"]
            ref_lufs = ref_m["lufs"]
        if ref_lufs is None:
            ref_lufs = -14.0

        calc = audio_tools.compute_loudness_match(
            tgt_m["lufs"],
            float(ref_lufs),
            tgt_m["true_peak_dbtp"],
            max_peak_dbtp=float(op.get("max_peak_dbtp", -1.0)),
        )
        tgt["gain_db"] = calc["applied_gain_db"]
        return {"ok": True, **calc, "summary": f"响度匹配 {tgt['id']} -> 增益 {tgt['gain_db']:+.2f} dB"}

    # --- Inspection & Validation ---
    def validate(self) -> list[dict[str, str]]:
        issues: list[dict[str, str]] = []
        videos = self.project["media"].get("videos") or []
        for v in videos:
            if v.get("path") and not Path(v["path"]).is_file():
                issues.append({"level": "warn", "code": "missing_video", "message": f"视频素材缺失：{v['path']}"})
        for at in self.audio_tracks:
            if at.get("path") and not Path(at["path"]).is_file():
                issues.append({"level": "warn", "code": "missing_audio", "message": f"音轨文件缺失：{at['path']}"})
        cursor = 0
        for c in self.video_clips:
            if c["length"] <= 0:
                issues.append({"level": "error", "code": "bad_length", "message": f"片段 {c['id']} 长度无效"})
            if c["start"] < cursor:
                issues.append({"level": "warn", "code": "overlap", "message": f"片段 {c['id']} 与前一段重叠"})
            cursor = c["start"] + c["length"]
            if not (0 <= c["source"] < len(videos)) and videos:
                issues.append({"level": "error", "code": "bad_source", "message": f"片段 {c['id']} 源索引越界"})
        return issues

    def summary(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "name": self.project["name"],
            "path": str(self.path) if self.path else "",
            "fps": round(self.fps, 4),
            "resolution": self.project["resolution"],
            "duration_sec": self.project["duration_sec"],
            "duration_frames": self.project["duration_frames"],
            "bpm": self.project["bpm"],
            "video_source_count": len(self.project["media"]["videos"]),
            "clip_count": len(self.video_clips),
            "audio_tracks": [
                {
                    "id": a["id"],
                    "name": a["name"],
                    "offset_sec": a["offset_sec"],
                    "gain_db": a["gain_db"],
                    "lufs": a["lufs"],
                    "mute": a["mute"],
                    "path": a["path"],
                }
                for a in self.audio_tracks
            ],
            "marker_count": len(self.markers),
            "issues": self.validate(),
        }
