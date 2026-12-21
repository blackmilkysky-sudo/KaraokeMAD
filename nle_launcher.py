"""Unified launcher for local external NLE & Karaoke software (AE / PR / AU / DaVinci / NicoKara)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import workflow_state as ws

FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

NLE_TOOLS: dict[str, dict[str, Any]] = {
    "after_effects": {
        "alias": "ae",
        "label": "Adobe After Effects",
        "short": "After Effects",
        "exe_filter": "AfterFX.exe (AfterFX.exe);;可执行文件 (*.exe)",
        "file_hint": ".jsx / .aep",
    },
    "premiere": {
        "alias": "pr",
        "label": "Adobe Premiere Pro",
        "short": "Premiere Pro",
        "exe_filter": "Adobe Premiere Pro.exe (Adobe Premiere Pro.exe);;可执行文件 (*.exe)",
        "file_hint": ".xml / .prproj",
    },
    "audition": {
        "alias": "au",
        "label": "Adobe Audition",
        "short": "Audition",
        "exe_filter": "Adobe Audition.exe (Adobe Audition.exe);;可执行文件 (*.exe)",
        "file_hint": ".sesx / 音频",
    },
    "davinci": {
        "alias": "davinci",
        "label": "DaVinci Resolve（达芬奇）",
        "short": "DaVinci Resolve",
        "exe_filter": "Resolve.exe (Resolve.exe);;可执行文件 (*.exe)",
        "file_hint": ".fcpxml",
    },
    "nicokara": {
        "alias": "nicokara",
        "label": "NicoKara Maker 3",
        "short": "NicoKara 3",
        "exe_filter": "NicoKaraMaker3.exe (NicoKaraMaker3.exe);;可执行文件 (*.exe)",
        "file_hint": ".n3proj",
    },
}

ALIAS_TO_KEY: dict[str, str] = {
    "ae": "after_effects",
    "after_effects": "after_effects",
    "aftereffects": "after_effects",
    "pr": "premiere",
    "premiere": "premiere",
    "premiere_pro": "premiere",
    "au": "audition",
    "audition": "audition",
    "davinci": "davinci",
    "resolve": "davinci",
    "n3": "nicokara",
    "nicokara": "nicokara",
}


def normalize_tool_key(name: str) -> str:
    k = str(name or "").strip().lower()
    if k in ALIAS_TO_KEY:
        return ALIAS_TO_KEY[k]
    raise ValueError(f"不支持的外部软件标识：{name!r}（可选 ae / pr / au / davinci / nicokara）")


resolve_tool_key = normalize_tool_key

EXPORT_KEY_PRIORITY: dict[str, tuple[str, ...]] = {
    "premiere": ("pr_merged_xml", "pr_xml", "premiere_xml"),
    "after_effects": ("ae_merged_jsx", "ae_jsx", "ae_lyrics"),
    "audition": ("au_sesx", "audition_sesx", "audio_sync_sesx", "backing_au_sesx"),
    "davinci": ("fcpxml", "davinci_fcpxml"),
    "nicokara": ("nico_copy",),
}


def resolve_export_target(
    exports: dict[str, Any] | None,
    tool_name: str,
    *,
    export_key: str = "",
    nicokara_project: str = "",
    fallback: str = "",
) -> str:
    """Resolve the best existing exported project/script file for a local NLE tool."""
    key = normalize_tool_key(tool_name)
    ex = exports or {}
    candidates = list(EXPORT_KEY_PRIORITY.get(key, ()))
    if export_key and export_key not in candidates:
        candidates.append(export_key)
    for k in candidates:
        val = ex.get(k, "")
        if isinstance(val, (str, Path)) and val and Path(val).is_file():
            return str(val)
    if key == "nicokara" and nicokara_project and Path(nicokara_project).is_file():
        return str(nicokara_project)
    if fallback and Path(fallback).is_file():
        return str(fallback)
    return ""


def available_nle_tools(ctx: ws.ProjectContext | None = None, *, refresh: bool = False) -> dict[str, dict[str, Any]]:
    """Return detection status for all supported local NLE & NicoKara tools."""
    env = ctx.environment(refresh=refresh) if ctx is not None else ws.detect_environment()
    tools = env.get("tools") or {}
    out: dict[str, dict[str, Any]] = {}
    for key, meta in NLE_TOOLS.items():
        info = tools.get(key) or {}
        out[key] = {
            **meta,
            "key": key,
            "found": bool(info.get("found")),
            "path": str(info.get("path") or ""),
        }
    return out


def available_tools(ctx: ws.ProjectContext | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
    """Return ordered list of all supported local NLE & NicoKara tools with detection status."""
    mapping = available_nle_tools(ctx, refresh=refresh)
    return [mapping[k] for k in NLE_TOOLS]


def find_tool_executable(tool_name: str, ctx: ws.ProjectContext | None = None) -> str:
    key = normalize_tool_key(tool_name)
    return available_nle_tools(ctx)[key]["path"]


def _is_utatsumugi_ae_merge(script: Path) -> bool:
    """Recognize only the merge scripts generated here, not arbitrary JSX."""
    try:
        with script.open(encoding="utf-8-sig") as f:
            return f.readline(192).startswith("// Utatsumugi (歌紡ぎ) Merged After Effects Script (")
    except (OSError, UnicodeError):
        return False


def _is_process_running(exe_name: str) -> bool:
    if sys.platform != "win32" or not exe_name:
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe_name}"],
            capture_output=True,
            creationflags=FLAGS,
            timeout=5,
        )
        return exe_name.lower().encode("ascii", "ignore") in res.stdout.lower()
    except Exception:
        return False


def _launch_store_nicokara(file_path: Path | None) -> bool:
    """Launch Microsoft Store packaged NicoKara Maker 3 reliably without WindowsApps ACL errors."""
    if sys.platform != "win32":
        return False
    if file_path is not None and file_path.is_file():
        try:
            os.startfile(str(file_path))
            return True
        except OSError:
            pass
    if ws.find_store_nicokara():
        try:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{ws.NICOKARA_STORE_AUMID}"])
            return True
        except OSError:
            pass
    return False


def launch_tool(
    tool_name: str,
    file_path: str | Path | None = "",
    *,
    ctx: ws.ProjectContext | None = None,
    executable: str | Path | None = None,
    reveal_dir: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Launch a detected local NLE / NicoKara application optionally passing a script/project file."""
    key = normalize_tool_key(tool_name)
    meta = NLE_TOOLS[key]
    exe = str(Path(executable).resolve()) if executable else find_tool_executable(key, ctx)
    target = Path(file_path).resolve() if (file_path and Path(file_path).exists()) else None

    if not exe or not Path(exe).is_file():
        # Special case: if .n3proj file exists and user wants NicoKara, OS association might still work
        if key == "nicokara" and target is not None and not dry_run:
            try:
                os.startfile(str(target))
                return {
                    "ok": True,
                    "tool": key,
                    "label": meta["label"],
                    "file": str(target),
                    "command": ["os.startfile", str(target)],
                    "message": f"已通过系统关联打开 {target.name}",
                }
            except OSError:
                pass
        return {
            "ok": False,
            "needs_setup": True,
            "tool": key,
            "label": meta["label"],
            "error": f"本机未检测到 {meta['label']}，请先在「工程与环境」中指定可执行文件路径。",
        }

    cmd: list[str]
    note = ""
    if key == "after_effects":
        if target is not None and target.suffix.lower() == ".jsx":
            if sys.platform == "win32" and _is_utatsumugi_ae_merge(target):
                # A stale AE decoding session can return black footage while
                # still rendering the subtitle layer. Start in a clean process
                # and leave the user's existing AE session alone.
                cmd = [exe, "-m", "-r", str(target)]
                note = f"正在新建 After Effects 实例执行 {target.name}，原窗口保持不动"
            else:
                cmd = [exe, "-r", str(target)]
                running = _is_process_running(Path(exe).name)
                note = (
                    f"已发送脚本 {target.name} 到正在运行的 After Effects"
                    if running
                    else f"正在启动 After Effects 并执行脚本 {target.name}"
                )
        elif target is not None:
            cmd = [exe, str(target)]
            note = f"已使用 After Effects 打开 {target.name}"
        else:
            cmd = [exe]
            note = "已启动 After Effects"
    elif key == "premiere":
        if target is not None and target.suffix.lower() in (".prproj", ".xml"):
            cmd = [exe, str(target)]
            note = (
                f"已启动 Premiere Pro 并传入 {target.name}（若未自动导入 XML，可在 PR 中拖拽或 文件→导入）"
                if target.suffix.lower() == ".xml"
                else f"已使用 Premiere Pro 打开 {target.name}"
            )
        else:
            cmd = [exe]
            note = "已启动 Premiere Pro"
    elif key == "audition":
        if target is not None:
            cmd = [exe, str(target)]
            note = f"已使用 Adobe Audition 打开 {target.name}"
        else:
            cmd = [exe]
            note = "已启动 Adobe Audition"
    elif key == "davinci":
        cmd = [exe]
        note = (
            f"已启动 DaVinci Resolve，请在媒体池导入 {target.name}"
            if target is not None
            else "已启动 DaVinci Resolve"
        )
    elif key == "nicokara":
        if "windowsapps" in exe.lower():
            cmd = ["shell:AppsFolder", str(target) if target else ""]
            if not dry_run:
                ok = _launch_store_nicokara(target)
                if not ok:
                    return {
                        "ok": False,
                        "tool": key,
                        "label": meta["label"],
                        "error": "无法拉起 Store 版 NicoKara Maker 3，请尝试双击 .n3proj 文件。",
                    }
            note = f"已使用 NicoKara Maker 3 打开 {target.name}" if target else "已启动 NicoKara Maker 3"
            return {
                "ok": True,
                "tool": key,
                "label": meta["label"],
                "executable": exe,
                "file": str(target) if target else "",
                "command": cmd,
                "message": note,
            }
        cmd = [exe, str(target)] if target is not None else [exe]
        note = f"已使用 NicoKara Maker 3 打开 {target.name}" if target else "已启动 NicoKara Maker 3"
    else:
        cmd = [exe, str(target)] if target is not None else [exe]
        note = f"已启动 {meta['label']}"

    if not dry_run:
        try:
            subprocess.Popen(cmd)
        except OSError as exc:
            return {
                "ok": False,
                "tool": key,
                "label": meta["label"],
                "error": f"启动 {meta['label']} 失败：{exc}",
            }
        if reveal_dir and target is not None and target.parent.is_dir() and sys.platform == "win32":
            try:
                os.startfile(str(target.parent))
            except OSError:
                pass

    return {
        "ok": True,
        "tool": key,
        "label": meta["label"],
        "executable": exe,
        "file": str(target) if target else "",
        "command": cmd,
        "message": note,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="探测或按用户指令启动本机剪辑/字幕软件 (AE / PR / AU / DaVinci / NicoKara)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="输出本机已安装的剪辑/字幕软件探测 JSON")
    p_l = sub.add_parser("launch", help="启动指定本机软件并可选传入脚本/工程文件")
    p_l.add_argument("tool", help="ae / pr / au / davinci / nicokara")
    p_l.add_argument("--file", default="", help="可选：要传入的 .jsx / .xml / .sesx / .fcpxml / .n3proj 文件路径")
    p_l.add_argument("--dry-run", action="store_true", help="仅返回将要执行的命令而不真正拉起软件")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        print(json.dumps({"tools": available_tools()}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "launch":
        res = launch_tool(args.tool, args.file or "", dry_run=bool(args.dry_run))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
