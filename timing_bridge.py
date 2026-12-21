"""External timing software bridge (StrangeUtaGame / SUG, Lin-K Lyrics, RhythmicaLyrics) + Agent CLI.

License-clean boundary: Utatsumugi NEVER embeds third-party GPL code. This module strictly
detects user-installed external executables, exchanges open text/JSON files ({原文||读音}, LRC, .sug),
launches the user's chosen external timing app, and imports timed results back into Utatsumugi.
"""
from __future__ import annotations

import argparse
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "vendor"), str(ROOT / "audio_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import auto_timing as at
import lyrics as lyrics_mod
import workflow_state as ws

# Normalized alias -> metadata
EXTERNAL_TIMERS: dict[str, dict[str, str]] = {
    "sug": {
        "alias": "sug",
        "tool_key": "strange_uta_game",
        "name": "StrangeUtaGame (SUG)",
        "short_name": "SUG",
        "repo_url": "https://github.com/karaoke-studio/StrangeUtaGame",
        "release_url": "https://github.com/karaoke-studio/StrangeUtaGame/releases",
        "exe_filter": "StrangeUtaGame (StrangeUtaGame.exe SUG.exe *.exe)",
    },
    "link": {
        "alias": "link",
        "tool_key": "link_lyrics",
        "name": "Lin-K Lyrics",
        "short_name": "Lin-K",
        "repo_url": "https://github.com/karaoke-studio/karaoke-studio",
        "release_url": "https://github.com/karaoke-studio/karaoke-studio/releases",
        "exe_filter": "Lin-K Lyrics (Lin-K Lyrics.exe Karaoke Studio.exe *.exe)",
    },
    "rl": {
        "alias": "rl",
        "tool_key": "rhythmica_lyrics",
        "name": "RhythmicaLyrics",
        "short_name": "RL",
        "repo_url": "https://www.vector.co.jp/soft/winnt/art/se492796.html",
        "release_url": "https://www.vector.co.jp/soft/winnt/art/se492796.html",
        "exe_filter": "RhythmicaLyrics (RhythmicaLyrics.exe *.exe)",
    },
}

_ALIAS_MAP: dict[str, str] = {
    "sug": "sug",
    "strangeutagame": "sug",
    "strange_uta_game": "sug",
    "link": "link",
    "lin-k": "link",
    "link_lyrics": "link",
    "karaoke-studio": "link",
    "karaokestudio": "link",
    "rl": "rl",
    "rhythmica": "rl",
    "rhythmica_lyrics": "rl",
}

_INLINE_RUBY_RE = re.compile(r"\{([^{}|]+?)\|\|([^{}|]+?)\}")
_TAG_SPLIT_RE = re.compile(r"(\[\d{2}:\d{2}(?:[.:]\d{2,3})?\]|<\d{2}:\d{2}(?:[.:]\d{2,3})?>)")


def normalize_tool_alias(name: str) -> str:
    key = _ALIAS_MAP.get((name or "").strip().lower())
    if not key:
        raise ValueError(f"不支持的外部打轴软件标识：{name!r}（支持 sug / link / rl）")
    return key


def inspect_external_timers(ctx: ws.ProjectContext | None = None) -> dict[str, dict[str, Any]]:
    """Return installation status, resolved paths, and official URLs for SUG / Lin-K / RL."""
    env = ctx.environment(refresh=False) if ctx is not None else ws.detect_environment()
    tools = env.get("tools", {})
    out: dict[str, dict[str, Any]] = {}
    for alias, meta in EXTERNAL_TIMERS.items():
        tinfo = tools.get(meta["tool_key"], {})
        path = str(tinfo.get("path") or "")
        out[alias] = {
            **meta,
            "path": path,
            "found": bool(path and Path(path).is_file()),
        }
    return out


# ---------------------------------------------------------------------------
# Lossless Inline Ruby ({原文||读音}) <-> Utatsumugi (@Ruby) Conversion
# ---------------------------------------------------------------------------

def to_inline_ruby(text: str) -> str:
    """Convert Utatsumugi lyrics + @Ruby rules to universal {原文||读音} inline format for SUG / Lin-K."""
    readings = lyrics_mod.ruby_map(text)
    if not readings:
        # Strip only @Ruby / @KMReading metadata lines; keep timestamps & body intact
        return "\n".join(
            ln for ln in text.splitlines()
            if not ln.lstrip().startswith(("@Ruby", "@KMReading"))
        ).rstrip() + ("\n" if text.endswith("\n") else "")

    # Sort longest surface first so multi-kanji words match before single kanji
    keys = sorted(readings.keys(), key=len, reverse=True)
    pat = re.compile("|".join(re.escape(k) for k in keys))

    out_lines: list[str] = []
    for raw in text.splitlines():
        if raw.lstrip().startswith(("@Ruby", "@KMReading")):
            continue
        if lyrics_mod.META.fullmatch(raw.strip()):
            out_lines.append(raw)
            continue
        # Preserve timestamp tags untouched while replacing surface text segments
        parts = _TAG_SPLIT_RE.split(raw)
        rebuilt: list[str] = []
        for idx, seg in enumerate(parts):
            if idx % 2 == 1:
                rebuilt.append(seg)
            elif seg:
                rebuilt.append(pat.sub(lambda m: f"{{{m.group(0)}||{readings[m.group(0)]}}}", seg))
        out_lines.append("".join(rebuilt))
    return "\n".join(out_lines).rstrip() + "\n"


def from_inline_ruby(text: str) -> str:
    """Convert {原文||读音} inline syntax (SUG / Lin-K export) back to Utatsumugi text + @Ruby rules."""
    ruby_order: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    existing_rules: list[str] = []
    body_lines: list[str] = []

    for raw in text.splitlines():
        if raw.lstrip().startswith(("@Ruby", "@KMReading")):
            existing_rules.append(raw)
            continue

        def _repl(m: re.Match[str]) -> str:
            surf = m.group(1).strip()
            read = m.group(2).strip()
            if surf and read and (surf, read) not in seen_pairs:
                seen_pairs.add((surf, read))
                ruby_order.append((surf, read))
            return surf

        body_lines.append(_INLINE_RUBY_RE.sub(_repl, raw))

    # Append newly discovered @Ruby entries without duplicating existing ones
    existing_surfaces = set()
    for r in existing_rules:
        if "=" in r:
            rhs = r.split("=", 1)[1]
            if "," in rhs:
                existing_surfaces.add(tuple(x.strip() for x in rhs.split(",", 1)))

    next_idx = len(existing_rules) + 1
    for surf, read in ruby_order:
        if (surf, read) not in existing_surfaces:
            existing_rules.append(f"@Ruby{next_idx}={surf},{read}")
            next_idx += 1

    res = "\n".join(body_lines).rstrip()
    if existing_rules:
        res = res + "\n" + "\n".join(existing_rules)
    return res + "\n"


# ---------------------------------------------------------------------------
# Schema-Tolerant .sug (JSON) Importer
# ---------------------------------------------------------------------------

def _to_sec(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return round(f, 3) if f >= 0 else None
    if isinstance(val, str):
        s = val.strip()
        m = re.match(r"^\[?(\d+):(\d+(?:\.\d+)?)\]?$", s)
        if m:
            return round(int(m.group(1)) * 60 + float(m.group(2)), 3)
        try:
            f = float(s)
            return round(f, 3) if f >= 0 else None
        except ValueError:
            return None
    return None


def _detect_ms_scale(raw_times: list[float]) -> float:
    """Heuristic: if max numeric timestamp > 18000 (>5 hours), assume milliseconds -> 0.001."""
    if not raw_times:
        return 1.0
    mx = max(raw_times)
    return 0.001 if mx > 18000.0 else 1.0


def parse_sug_project(path: str | Path) -> at.TimedDocument:
    """Parse a StrangeUtaGame (.sug) JSON project into Utatsumugi's TimedDocument (schema-tolerant)."""
    p = Path(path).resolve(strict=True)
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("无效的 .sug 工程文件（根节点不是 JSON 对象）。")

    raw_sentences = (
        data.get("sentences")
        or data.get("lines")
        or (data.get("project", {}) if isinstance(data.get("project"), dict) else {}).get("sentences")
        or []
    )
    if not isinstance(raw_sentences, list):
        raise ValueError(".sug 工程中未找到句子列表。")

    # Pass 1: collect numeric timestamps to detect seconds vs milliseconds cleanly
    sample_times: list[float] = []
    for sent in raw_sentences:
        if not isinstance(sent, dict):
            continue
        chars = sent.get("characters") or sent.get("chars") or sent.get("tokens") or []
        if isinstance(chars, list):
            for ch in chars:
                if isinstance(ch, dict):
                    for k in ("start", "start_time", "startTime", "time", "end", "end_time", "endTime"):
                        v = _to_sec(ch.get(k))
                        if v is not None:
                            sample_times.append(v)
    scale = _detect_ms_scale(sample_times)

    doc = at.TimedDocument()
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    title = meta.get("title") or data.get("title")
    artist = meta.get("artist") or data.get("artist")
    if title:
        doc.header_lines.append(f"[ti:{title}]")
    if artist:
        doc.header_lines.append(f"[ar:{artist}]")
    dur = _to_sec(data.get("audio_duration") or data.get("duration") or meta.get("duration"))
    if dur is not None:
        doc.duration_sec = round(dur * scale, 3)

    ruby_pairs: list[tuple[str, str]] = []
    seen_rubies: set[tuple[str, str]] = set()

    for idx, sent in enumerate(raw_sentences):
        if not isinstance(sent, dict):
            continue
        chars = sent.get("characters") or sent.get("chars") or sent.get("tokens") or []
        tokens: list[at.TimedToken] = []
        if isinstance(chars, list) and chars:
            for ch in chars:
                if not isinstance(ch, dict):
                    continue
                txt = str(ch.get("text") or ch.get("char") or ch.get("character") or ch.get("surface") or "")
                if not txt:
                    continue
                st = _to_sec(ch.get("start") if ch.get("start") is not None else (ch.get("start_time") if ch.get("start_time") is not None else (ch.get("startTime") if ch.get("startTime") is not None else ch.get("time"))))
                en = _to_sec(ch.get("end") if ch.get("end") is not None else (ch.get("end_time") if ch.get("end_time") is not None else ch.get("endTime")))
                if st is not None:
                    st = round(st * scale, 3)
                if en is not None:
                    en = round(en * scale, 3)
                rk = str(ch.get("ruby") or ch.get("kana") or ch.get("reading") or "")
                tokens.append(at.TimedToken(text=txt, start=st, end=en, kana=rk, confidence=1.0, manual=(st is not None)))

            # Fill missing token end times from next token start
            for k in range(len(tokens)):
                if tokens[k].start is not None and (tokens[k].end is None or tokens[k].end <= tokens[k].start):
                    if k + 1 < len(tokens) and tokens[k + 1].start is not None and tokens[k + 1].start > tokens[k].start:
                        tokens[k].end = tokens[k + 1].start
                    else:
                        tokens[k].end = round(tokens[k].start + 0.25, 3)

            # Extract sentence-level rubies if present (SUG v0.3 Ruby / RubyPart model)
            rubies = sent.get("rubies") or sent.get("ruby_groups") or []
            if isinstance(rubies, list):
                full_chars = [t.text for t in tokens]
                for rb in rubies:
                    if not isinstance(rb, dict):
                        continue
                    surf = str(rb.get("surface") or rb.get("text") or rb.get("base") or "")
                    if not surf and isinstance(rb.get("start_index"), int) and isinstance(rb.get("end_index"), int):
                        surf = "".join(full_chars[rb["start_index"] : rb["end_index"]])
                    read = str(rb.get("reading") or rb.get("ruby") or rb.get("kana") or "")
                    if not read and isinstance(rb.get("parts"), list):
                        read = "".join(str(pt.get("text") or pt.get("ruby") or "") for pt in rb["parts"] if isinstance(pt, dict))
                    if surf and read and (surf, read) not in seen_rubies:
                        seen_rubies.add((surf, read))
                        ruby_pairs.append((surf, read))

        elif isinstance(sent.get("text"), str) and sent["text"].strip():
            raw_line = from_inline_ruby(sent["text"]).strip()
            sub_doc = at.parse_lrc_document(raw_line)
            if sub_doc.lines:
                tokens = sub_doc.lines[0].tokens
                for r in sub_doc.trailing_rules:
                    if r not in doc.trailing_rules:
                        doc.trailing_rules.append(r)

        if not tokens:
            continue
        raw_text = "".join(t.text for t in tokens)
        s0 = next((t.start for t in tokens if t.start is not None), None)
        e0 = next((t.end for t in reversed(tokens) if t.end is not None), None)
        doc.lines.append(at.TimedLine(index=len(doc.lines), raw=raw_text, tokens=tokens, anchor_start=s0, anchor_end=e0))

    for i, (surf, read) in enumerate(ruby_pairs, 1):
        rule = f"@Ruby{i}={surf},{read}"
        if rule not in doc.trailing_rules:
            doc.trailing_rules.append(rule)

    return doc


def import_external_timing(
    path: str | Path,
    reference_lyrics_text: str = "",
) -> tuple[at.TimedDocument, str]:
    """Import a timed result from SUG / Lin-K / RL (.sug, .lrc, or inline-ruby .txt) back to Utatsumugi."""
    p = Path(path).resolve(strict=True)
    if p.suffix.lower() == ".sug":
        doc = parse_sug_project(p)
    else:
        raw, _ = lyrics_mod.read_text(p)
        normalized = from_inline_ruby(raw) if _INLINE_RUBY_RE.search(raw) else raw
        doc = at.parse_lrc_document(normalized)

    # Preserve any @Ruby / @KMReading rules from Utatsumugi's original draft if external export stripped them
    if reference_lyrics_text:
        existing_set = set(doc.trailing_rules)
        for ln in reference_lyrics_text.splitlines():
            if ln.lstrip().startswith(("@Ruby", "@KMReading")) and ln not in existing_set:
                doc.trailing_rules.append(ln)
                existing_set.add(ln)

    return doc, at.render_lrc_document(doc)


# ---------------------------------------------------------------------------
# Handoff Bundle & Launcher (UI + Agent CLI)
# ---------------------------------------------------------------------------

def prepare_handoff_bundle(
    lyrics_path: str | Path = "",
    audio_path: str | Path = "",
    tool_alias: str = "sug",
    out_dir: str | Path | None = None,
    project_file: str | Path = "",
    lyrics_text: str = "",
) -> dict[str, Any]:
    """Create a clean handoff folder containing inline-ruby text, RL-compatible LRC, and bridge_manifest.json."""
    alias = normalize_tool_alias(tool_alias)
    lyr_p = Path(lyrics_path).resolve() if lyrics_path and Path(lyrics_path).is_file() else None
    aud_p = Path(audio_path).resolve() if audio_path and Path(audio_path).is_file() else None

    if out_dir:
        bridge_dir = Path(out_dir).expanduser().resolve()
    elif lyr_p:
        bridge_dir = lyr_p.parent / f".utatsumugi_bridge_{alias}"
    elif aud_p:
        bridge_dir = aud_p.parent / f".utatsumugi_bridge_{alias}"
    else:
        bridge_dir = ROOT / "bridge_out" / alias
    bridge_dir.mkdir(parents=True, exist_ok=True)

    stem = lyr_p.stem if lyr_p else (aud_p.stem if aud_p else "song")
    raw_text = lyrics_text
    if not raw_text and lyr_p:
        raw_text, _ = lyrics_mod.read_text(lyr_p)

    inline_file = ""
    lrc_file = ""
    if raw_text:
        p_inline = bridge_dir / f"{stem}_inline_ruby.txt"
        p_inline.write_text(to_inline_ruby(raw_text), encoding="utf-8")
        inline_file = str(p_inline.resolve())

        p_lrc = bridge_dir / f"{stem}_for_{alias}.lrc"
        p_lrc.write_text(raw_text, encoding="utf-8")
        lrc_file = str(p_lrc.resolve())

    manifest = {
        "schema": "utatsumugi.timing_bridge.v1",
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "target_tool": alias,
        "target_name": EXTERNAL_TIMERS[alias]["name"],
        "project_file": str(Path(project_file).resolve()) if project_file and Path(project_file).exists() else "",
        "source_lyrics": str(lyr_p) if lyr_p else "",
        "source_audio": str(aud_p) if aud_p else "",
        "inline_ruby_file": inline_file,
        "lrc_file": lrc_file,
        "bridge_dir": str(bridge_dir),
        "import_back_cli": (
            f'.\\runtime\\python.exe -X utf8 timing_bridge.py import-result "<外部导出的.lrc或.sug>"'
            + (f' --project "{Path(project_file).resolve()}"' if project_file and Path(project_file).exists() else "")
        ),
    }
    manifest_path = bridge_dir / "bridge_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path.resolve())
    return manifest


def launch_external_timer(
    tool_alias: str,
    *,
    ctx: ws.ProjectContext | None = None,
    exe_override: str = "",
    lyrics_path: str = "",
    audio_path: str = "",
    lyrics_text: str = "",
    out_dir: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prepare handoff bundle and launch StrangeUtaGame / Lin-K Lyrics / RhythmicaLyrics."""
    alias = normalize_tool_alias(tool_alias)
    meta = EXTERNAL_TIMERS[alias]
    exe = exe_override.strip() if exe_override else ""
    if not exe:
        info = inspect_external_timers(ctx).get(alias, {})
        exe = info.get("path", "")

    proj_file = str(ctx.project_file) if (ctx is not None and ctx.project_file) else ""
    bundle = prepare_handoff_bundle(
        lyrics_path=lyrics_path,
        audio_path=audio_path,
        tool_alias=alias,
        out_dir=out_dir or None,
        project_file=proj_file,
        lyrics_text=lyrics_text,
    )

    if not exe or not Path(exe).is_file():
        return {
            "ok": False,
            "launched": False,
            "needs_setup": True,
            "tool": alias,
            "name": meta["name"],
            "download_url": meta["release_url"],
            "repo_url": meta["repo_url"],
            "error": f"未检测到已安装的 {meta['name']}，请先指定可执行文件路径或从 GitHub Release 下载。",
            "bundle": bundle,
        }

    exe_path = Path(exe).resolve()
    if alias == "rl":
        cmd = [str(exe_path)]
        if bundle["source_audio"]:
            cmd += ["/songfile", bundle["source_audio"]]
        target_lrc = bundle["source_lyrics"] or bundle["lrc_file"]
        if target_lrc:
            cmd += ["/lyricsfile", target_lrc]
        cmd.append("/autocheck")
    else:
        # SUG and Lin-K Lyrics launch cleanly as standalone desktop apps; passing a .sug if provided
        cmd = [str(exe_path)]
        if lyrics_path and Path(lyrics_path).suffix.lower() == ".sug" and Path(lyrics_path).is_file():
            cmd.append(str(Path(lyrics_path).resolve()))

    pid = None
    if not dry_run:
        proc = subprocess.Popen(cmd, cwd=str(exe_path.parent))
        pid = proc.pid

    if ctx is not None:
        ctx.set_extra(
            "timing_bridge",
            {
                "last_tool": alias,
                "last_manifest": bundle["manifest_path"],
                "last_bridge_dir": bundle["bridge_dir"],
            },
        )

    return {
        "ok": True,
        "launched": not dry_run,
        "dry_run": dry_run,
        "needs_setup": False,
        "tool": alias,
        "name": meta["name"],
        "executable": str(exe_path),
        "command": cmd,
        "pid": pid,
        "bundle": bundle,
    }


def build_agent_cli_command(
    tool_alias: str = "sug",
    lyrics_path: str = "",
    audio_path: str = "",
    project_file: str = "",
) -> str:
    alias = normalize_tool_alias(tool_alias)
    parts = [r".\runtime\python.exe", "-X", "utf8", "timing_bridge.py", "launch", alias]
    if lyrics_path:
        parts += ["--lyrics", f'"{lyrics_path}"']
    if audio_path:
        parts += ["--audio", f'"{audio_path}"']
    if project_file:
        parts += ["--project", f'"{project_file}"']
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Agent CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="歌紡ぎ (Utatsumugi) 外部打轴软件桥接 CLI（SUG / Lin-K / RL）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="检查本机 SUG / Lin-K Lyrics / RhythmicaLyrics 安装状态")

    sp_set = sub.add_parser("set-tool", help="持久化指定外部打轴软件可执行文件路径")
    sp_set.add_argument("tool", choices=("sug", "link", "rl"))
    sp_set.add_argument("exe_path", type=Path)

    sp_prep = sub.add_parser("prepare", help="仅导出 {原文||读音} 交接包与 bridge_manifest.json")
    sp_prep.add_argument("tool", choices=("sug", "link", "rl"))
    sp_prep.add_argument("--lyrics", default="")
    sp_prep.add_argument("--audio", default="")
    sp_prep.add_argument("--out-dir", default="")
    sp_prep.add_argument("--project", default="")

    sp_launch = sub.add_parser("launch", help="导出交接包并直接启动 SUG / Lin-K / RL")
    sp_launch.add_argument("tool", choices=("sug", "link", "rl"))
    sp_launch.add_argument("--lyrics", default="")
    sp_launch.add_argument("--audio", default="")
    sp_launch.add_argument("--exe", default="")
    sp_launch.add_argument("--out-dir", default="")
    sp_launch.add_argument("--project", default="")
    sp_launch.add_argument("--dry-run", action="store_true")

    sp_imp = sub.add_parser("import-result", help="回读 SUG / Lin-K 导出的 .sug 或 .lrc 并同步到工程")
    sp_imp.add_argument("source", type=Path)
    sp_imp.add_argument("--reference-lyrics", default="")
    sp_imp.add_argument("--output", type=Path, default=None)
    sp_imp.add_argument("--project", default="")

    args = p.parse_args(argv)
    try:
        if args.cmd == "status":
            print(json.dumps({"ok": True, "timers": inspect_external_timers()}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "set-tool":
            alias = normalize_tool_alias(args.tool)
            tkey = EXTERNAL_TIMERS[alias]["tool_key"]
            ctx = ws.ProjectContext()
            ctx.set_tool_path(tkey, str(args.exe_path))
            print(json.dumps({"ok": True, "tool": alias, "tool_key": tkey, "path": ctx.tool_path(tkey)}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "prepare":
            bundle = prepare_handoff_bundle(
                lyrics_path=args.lyrics,
                audio_path=args.audio,
                tool_alias=args.tool,
                out_dir=args.out_dir or None,
                project_file=args.project,
            )
            print(json.dumps({"ok": True, "bundle": bundle}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "launch":
            ctx = ws.ProjectContext()
            if args.project and Path(args.project).exists():
                ctx.open_project(args.project)
            lyr = args.lyrics or ctx.active_lyrics()
            aud = args.audio or ctx.vocals_audio or ctx.primary_audio()
            res = launch_external_timer(
                args.tool,
                ctx=ctx,
                exe_override=args.exe,
                lyrics_path=lyr,
                audio_path=aud,
                out_dir=args.out_dir,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 2

        if args.cmd == "import-result":
            ref_txt = ""
            if args.reference_lyrics and Path(args.reference_lyrics).is_file():
                ref_txt, _ = lyrics_mod.read_text(args.reference_lyrics)
            ctx = None
            if args.project and Path(args.project).exists():
                ctx = ws.ProjectContext()
                ctx.open_project(args.project)
                if not ref_txt and ctx.lyrics_file and Path(ctx.lyrics_file).is_file():
                    ref_txt, _ = lyrics_mod.read_text(ctx.lyrics_file)
            doc, lrc_text = import_external_timing(args.source, reference_lyrics_text=ref_txt)
            saved = ""
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(lrc_text, encoding="utf-8")
                saved = str(args.output.resolve())
            elif ctx is not None:
                out_p = ctx.working_dir() / f"{ctx.song_title}_timed.lrc"
                out_p.write_text(lrc_text, encoding="utf-8")
                saved = str(out_p.resolve())
            if ctx is not None and saved:
                ctx.update(timed_lrc=saved)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "source": str(args.source.resolve()),
                        "lines": len(doc.lines),
                        "saved_to": saved,
                        "ruby_rules": len(doc.trailing_rules),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
