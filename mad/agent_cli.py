"""Agent-first JSON CLI for inspecting, editing, audio-aligning, and exchanging MAD projects.

Examples:
  .\\runtime\\python.exe -X utf8 mad\\agent_cli.py inspect path/to/mad_project.json
  .\\runtime\\python.exe -X utf8 mad\\agent_cli.py clips path/to/mad_project.json --limit 20
  .\\runtime\\python.exe -X utf8 mad\\agent_cli.py edit path/to/mad_project.json --ops '[{"op":"set_clip_props","clip_id":"c003","effect":"push"}]'
  .\\runtime\\python.exe -X utf8 mad\\agent_cli.py align-audio path/to/mad_project.json --ref A1 --target A2 --match-lufs
  .\\runtime\\python.exe -X utf8 mad\\agent_cli.py export path/to/mad_project.json --targets pr_xml,fcpxml,au_sesx,ae_jsx,edl
  .\\runtime\\python.exe -X utf8 mad\\agent_cli.py import-nle path/to/edit.xml --output path/to/mad_project.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT.parent), str(ROOT.parent / "audio_vendor"), str(ROOT.parent / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audio_tools
import interchange
import project_ir as ir


def _dump(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_inspect(args: argparse.Namespace) -> int:
    sess = ir.TimelineSession.load(args.project)
    out = sess.summary()
    out["instructions"] = sess.project["metadata"].get("instructions","")
    if "vision_runtime" in sess.project["metadata"]:
        out["vision_runtime"] = sess.project["metadata"]["vision_runtime"]
    if args.with_shots:
        lib = ir.load_shot_library(sess.project, sess.path)
        out["shot_library_count"] = len(lib)
        out["sample_shots"] = list(lib.keys())[:30]
    _dump(out)
    return 0


def cmd_clips(args: argparse.Namespace) -> int:
    sess = ir.TimelineSession.load(args.project)
    fps = sess.fps
    clips = sess.video_clips
    start_i = max(0, args.offset)
    end_i = start_i + args.limit if args.limit > 0 else len(clips)
    rows = []
    for c in clips[start_i:end_i]:
        rows.append(
            {
                "id": c["id"],
                "shot": c["shot"],
                "source": c["source"],
                "start_frame": c["start"],
                "start_sec": round(c["start"] / fps, 3),
                "length_frames": c["length"],
                "length_sec": round(c["length"] / fps, 3),
                "source_in_frame": c["frame"],
                "effect": c["effect"],
                "lyric": c["lyric"],
                "note": c["note"],
            }
        )
    _dump({"total": len(clips), "offset": start_i, "clips": rows})
    return 0


def cmd_shots(args: argparse.Namespace) -> int:
    sess = ir.TimelineSession.load(args.project)
    lib = ir.load_shot_library(sess.project, sess.path)
    import shot_vision
    items = []
    for key, s in lib.items():
        span = int(s["end"]) - int(s["start"])
        if args.min_frames and span < args.min_frames:
            continue
        info=s.get('vision',{})
        if args.target and not info.get('target'):
            continue
        if args.query and args.query.lower() not in (key+' '+shot_vision.label(info)).lower():
            continue
        items.append(
            {
                "vision":info,
                "shot": key,
                "source": s.get("source", 0),
                "start": s["start"],
                "end": s["end"],
                "span_frames": span,
                "motion": s.get("motion", 0.0),
            }
        )
    if args.target:
        items.sort(key=lambda it:-it['vision'].get('similarity',0))
    results=items[:args.limit] if args.limit>0 else items
    if args.sheet:
        shot_vision.contact_sheet(sess.project['media']['videos'],results,args.sheet)
    _dump({"total":len(items),"shots":results})
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    sess = ir.TimelineSession.load(args.project)
    if args.ops_file:
        ops = json.loads(Path(args.ops_file).read_text(encoding="utf-8-sig"))
    elif args.ops:
        ops = json.loads(args.ops)
    else:
        raise ValueError("请提供 --ops JSON 字符串或 --ops-file 文件路径。")
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list):
        raise ValueError("ops 必须是对象或对象数组。")

    results = sess.apply_ops(ops)
    saved_to = None
    if not args.dry_run:
        target = Path(args.output).resolve() if args.output else sess.path
        saved_to = str(sess.save(target, also_write_legacy=args.sync_legacy))
    _dump(
        {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "saved_to": saved_to,
            "results": results,
            "summary": sess.summary(),
        }
    )
    return 0


def cmd_align_audio(args: argparse.Namespace) -> int:
    sess = ir.TimelineSession.load(args.project)
    ops: list[dict[str, Any]] = [
        {
            "op": "align_audio",
            "ref_track_id": args.ref,
            "target_track_id": args.target,
            "max_offset_sec": args.max_offset,
        }
    ]
    if args.match_lufs:
        ops.append(
            {
                "op": "match_loudness",
                "ref_track_id": args.ref if args.target_lufs is None else None,
                "target_track_id": args.target,
                "target_lufs": args.target_lufs,
                "max_peak_dbtp": args.max_peak,
            }
        )
    results = sess.apply_ops(ops)
    saved = str(sess.save(Path(args.output).resolve() if args.output else sess.path))
    _dump({"ok": True, "saved_to": saved, "results": results, "audio_tracks": sess.audio_tracks})
    return 0


def cmd_measure_audio(args: argparse.Namespace) -> int:
    info = audio_tools.probe_audio_info(args.audio)
    loud = audio_tools.measure_loudness(args.audio)
    _dump({**info, **loud})
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    sess = ir.TimelineSession.load(args.project)
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    out_dir = Path(args.output_dir).resolve() if args.output_dir else sess.path.parent
    exported = interchange.export_targets(sess.project, out_dir, targets)
    if exported:
        out_dir = Path(next(iter(exported.values()))).parent
    _dump({"ok": True, "project": str(sess.path), "output_dir": str(out_dir), "exports": exported,
           "warnings": interchange.export_warnings(sess.project, exported)})
    return 0


def cmd_import_nle(args: argparse.Namespace) -> int:
    base = None
    if args.merge_into:
        base = ir.TimelineSession.load(args.merge_into).project
    proj = interchange.import_nle(args.source, base_project=base)
    out = Path(args.output).resolve() if args.output else Path(args.source).resolve().with_name("mad_project.json")
    sess = ir.TimelineSession(proj, path=out)
    saved = sess.save(out)
    _dump({"ok": True, "saved_to": str(saved), "summary": sess.summary()})
    return 0


def cmd_materials(args):
    from assets import discover, previews
    plan = discover(args.folder)
    plan["instructions"] = args.instructions
    if args.previews:
        plan["previews"] = previews(plan,args.previews)
    if args.output:
        with args.output.open("x",encoding="utf8") as stream:
            json.dump(plan,stream,ensure_ascii=False,indent=2)
        _dump({"ok":True,"plan":str(args.output),"count":len(plan["assets"])})
    else:
        _dump(plan)
    return 0


def cmd_review(args):
    import assets
    plan = json.loads(args.plan.read_text(encoding="utf-8-sig"))
    assets.validate(plan)
    sys.path[:0] = [str(ROOT.parent),str(ROOT.parent / "ui_vendor")]
    from PySide6 import QtWidgets
    from qt_ui.theme import THEME
    from qt_ui.mad_materials import MaterialDialog
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app.setStyle("Fusion")
    THEME.apply_to_app()
    dialog = MaterialDialog(plan)
    if not dialog.exec():
        _dump({"ok":False,"cancelled":True})
        return 2
    if args.output:
        with args.output.open("x",encoding="utf8") as stream:
            json.dump(dialog.plan,stream,ensure_ascii=False,indent=2)
        _dump({"ok":True,"plan":str(args.output)})
    else:
        _dump(dialog.plan)
    return 0


def cmd_review_plan(args):
    import shot_vision
    sess=ir.TimelineSession.load(args.project)
    library=ir.load_shot_library(sess.project,sess.path)
    if args.patch:
        updates=json.loads(args.patch.read_text(encoding='utf-8-sig'))
        sess.review_shots(library,updates)
    plan=shot_vision.review_plan(sess.project)
    with args.output.open('x',encoding='utf8') as f:
        json.dump(plan,f,ensure_ascii=False,indent=2)
    _dump({'ok':True,'plan':str(args.output),'overrides':len(plan['vision'].get('shots',{}))})
    return 0


def cmd_quality(args):
    import quality
    sess=ir.TimelineSession.load(args.project)
    previews={} if args.issue_sheet else None
    report=quality.inspect(sess.project,ir.load_shot_library(sess.project,sess.path),args.frames or previews is not None,
                           previews=previews,vision_backend=args.vision_backend)
    if args.cue_sheet:
        count=quality.cue_sheet(sess.project,report,args.cue_sheet)
        report['cue_sheet']=str(args.cue_sheet) if count else None
    if previews is not None:
        count=quality.issue_sheet(sess.project,report,previews,args.issue_sheet)
        report['issue_sheet']=str(args.issue_sheet) if count else None
    if args.output:
        with args.output.open('x',encoding='utf8') as stream:
            json.dump(report,stream,ensure_ascii=False,indent=2)
        _dump(dict(path=str(args.output),clips=report['clips'],errors=report['errors'],issues=len(report['issues']),
                   text_detection=report.get('text_detection'),issue_sheet=report.get('issue_sheet'),
                   cue_sheet=report.get('cue_sheet'),cue_matches=report['cue_matches'],cues=len(report['lyric_cues'])))
    else:
        _dump(report)
    return 0


def cmd_autocut(args):
    from workflow import build
    config = json.loads(args.plan.read_text(encoding="utf-8-sig"))
    config.update(audio=str(args.audio.resolve()),output=str(args.output.resolve()))
    if args.lyrics:
        config["lyrics"] = str(args.lyrics.resolve())
    opts=config.setdefault('vision',{})
    if args.vision_backend:
        opts['backend']=args.vision_backend
    if args.multi_frame is not None:
        opts['multi_frame']=args.multi_frame
    if args.vision or args.multi_frame or args.reference or args.strict or args.avoid_reference:
        opts['enabled']=True
    for key, value in [('character',args.character),('references',args.reference),
                       ('avoid_references',args.avoid_reference),('threshold',args.threshold),('strict',args.strict)]:
        if value is not None:
            opts[key]=value
    for key in ('references','avoid_references'):
        if opts.get(key):
            opts[key]=[str(Path(p).resolve()) for p in opts[key]]
    out = build(config, lambda message: print(message,file=sys.stderr))
    _dump({"ok":True,"project":str(out/"mad_project.json"),"job":str(out/"job.json")})
    return 0


def cmd_render(args):
    from render import render
    session = ir.TimelineSession.load(args.project)
    target = render(session.project,args.output,args.fps,
                    lambda index,total: print(f"{index+1}/{total}",file=sys.stderr))
    _dump({"ok":True,"video":str(target),"fps":args.fps})
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Utatsumugi (歌紡ぎ) Agent-First MAD Editing & NLE Interchange CLI")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("materials",help="扫描文件夹并生成可编辑的图片、视频用途方案")
    sp.add_argument("folder",type=Path)
    sp.add_argument("--instructions",default="")
    sp.add_argument("--previews",type=Path,help="用于生成选材拼图的新目录")
    sp.add_argument("--output",type=Path)
    sp.set_defaults(func=cmd_materials)

    sp = sub.add_parser("review",help="弹窗查看和确认 Agent 素材方案")
    sp.add_argument("plan",type=Path)
    sp.add_argument("--output",type=Path)
    sp.set_defaults(func=cmd_review)

    sp = sub.add_parser("autocut",help="用素材方案和歌曲生成初剪")
    sp.add_argument("plan",type=Path)
    sp.add_argument("--audio",type=Path,required=True)
    sp.add_argument("--lyrics",type=Path)
    sp.add_argument("--output",type=Path,required=True)
    sp.add_argument('--vision',action='store_true',help='本机识别场景与动漫角色')
    sp.add_argument('--vision-backend',choices=('auto','directml','cuda','cpu'),
                    help='人脸和文字检测，默认 GPU 优先，CPU 较慢，不建议日常使用')
    sp.add_argument('--multi-frame',action=argparse.BooleanOptionalAction,default=None,
                    help='按镜头提取三帧，复核角色和意象、比较整曲构图。--no-multi-frame 使用单帧')
    sp.add_argument('--character')
    sp.add_argument('--reference',action='append',help='单人参考图，可重复')
    sp.add_argument('--avoid-reference',action='append',help='易混淆的其他角色参考图，可重复')
    sp.add_argument('--strict',action='store_true',default=None,help='自动选段仅限命中主角的镜头')
    sp.add_argument('--threshold',type=float)
    sp.set_defaults(func=cmd_autocut)

    sp=sub.add_parser('review-plan',help='按人工标注另存可复用的素材方案')
    sp.add_argument('project',type=Path)
    sp.add_argument('--patch',type=Path)
    sp.add_argument('--output',type=Path,required=True)
    sp.set_defaults(func=cmd_review_plan)

    sp=sub.add_parser('quality',help='检查时间线和源镜头边缘')
    sp.add_argument('project',type=Path)
    sp.add_argument('--frames',action='store_true',help='实际解码片段首尾，检查闪帧及角标')
    sp.add_argument('--vision-backend',choices=('auto','directml','cuda','cpu'),
                    help='覆盖工程中逐镜文字检测设备，仅本次有效')
    sp.add_argument('--output',type=Path)
    sp.add_argument('--issue-sheet',type=Path,help='逐镜检查并另存可疑源帧拼图 PNG，有疑点时生成')
    sp.add_argument('--cue-sheet',type=Path,help='另存唱到歌词意象时的实际源帧拼图 PNG')
    sp.set_defaults(func=cmd_quality)

    sp = sub.add_parser("render",help="使用内置 FFmpeg 直接导出 MP4")
    sp.add_argument("project",type=Path)
    sp.add_argument("--fps",type=int,choices=[24,30,60],default=60)
    sp.add_argument("--output",type=Path,required=True)
    sp.set_defaults(func=cmd_render)

    sp = sub.add_parser("inspect", help="输出工程摘要、轨道状态与校验问题")
    sp.add_argument("project", type=Path)
    sp.add_argument("--with-shots", action="store_true")
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("clips", help="列出视频轨片段列表")
    sp.add_argument("project", type=Path)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--limit", type=int, default=100)
    sp.set_defaults(func=cmd_clips)

    sp = sub.add_parser("shots", help="列出可用素材镜头库")
    sp.add_argument("project", type=Path)
    sp.add_argument("--min-frames", type=int, default=0)
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument('--target',action='store_true')
    sp.add_argument('--query',help='搜索镜头号、角色或标签')
    sp.add_argument('--sheet',type=Path,help='保存带编号的镜头拼图 PNG')
    sp.set_defaults(func=cmd_shots)

    sp = sub.add_parser("edit", help="按原子操作列表批量修改工程")
    sp.add_argument("project", type=Path)
    sp.add_argument("--ops", type=str, default="")
    sp.add_argument("--ops-file", type=Path, default=None)
    sp.add_argument("--output", type=Path, default=None)
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--sync-legacy", action="store_true")
    sp.set_defaults(func=cmd_edit)

    sp = sub.add_parser("align-audio", help="波形互相关对齐音轨并可选匹配 LUFS 响度")
    sp.add_argument("project", type=Path)
    sp.add_argument("--ref", default="A1")
    sp.add_argument("--target", required=True)
    sp.add_argument("--max-offset", type=float, default=12.0)
    sp.add_argument("--match-lufs", action="store_true")
    sp.add_argument("--target-lufs", type=float, default=None)
    sp.add_argument("--max-peak", type=float, default=-1.0)
    sp.add_argument("--output", type=Path, default=None)
    sp.set_defaults(func=cmd_align_audio)

    sp = sub.add_parser("measure-audio", help="测量单个音频文件的时长、LUFS 与真峰值")
    sp.add_argument("audio", type=Path)
    sp.set_defaults(func=cmd_measure_audio)

    sp = sub.add_parser("export", help="批量导出 PR/AE/达芬奇/AU/EDL 工程")
    sp.add_argument("project", type=Path)
    sp.add_argument("--targets", default="pr_xml,fcpxml,au_sesx,ae_jsx,pr_jsx,edl")
    sp.add_argument("--output-dir", type=Path, default=None)
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("import-nle", help="从 PR XML / 达芬奇 FCPXML / AU SESX 导入为统一 IR")
    sp.add_argument("source", type=Path)
    sp.add_argument("--output", type=Path, default=None)
    sp.add_argument("--merge-into", type=Path, default=None, help="导入 AU .sesx 时合并音轨与标记到已有工程")
    sp.set_defaults(func=cmd_import_nle)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        _dump({"ok": False, "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
