"""Review readings from automation clients. Network searches require explicit names."""
import argparse
import json
from pathlib import Path
import sys
import lyrics
import lyric_files
import proofing
import readings
import ruby_positions as rp

def main():
    parser=argparse.ArgumentParser(description='歌词人名与听音核对，返回逐位置 JSON 报告')
    parser.add_argument('source',type=Path)
    parser.add_argument('--name',action='append',default=[],help='联网核对此姓名，可多次指定')
    parser.add_argument('--audio',type=Path,help='原唱或人声文件')
    parser.add_argument('--extract',action='store_true',help='先分离人声')
    parser.add_argument('--output',type=Path,help='另存高置信修正后的注音 LRC')
    args=parser.parse_args()
    if args.extract and not args.audio:
        parser.error('使用 --extract 时请同时指定 --audio。')
    raw,enc=lyrics.read_text(args.source)
    base=rp.with_reference(args.source,lyric_files.normalize(raw,args.source.suffix))
    dictionary=lyric_files.load_preferences().get('dictionary',{})
    draft,warnings=readings.annotate(base,'kana',dictionary)
    lines,words=rp.index_text(draft,warnings)
    protected={w.key for w in rp.index_text(base)[1] if w.raw or w.local}
    def report(progress,message):
        print(f'{progress:5.1%}  {message}',file=sys.stderr,flush=True)
    found=[]
    times={}
    if args.name:
        found=proofing.check_names(args.name,lines,words,report)
    if args.audio:
        import singing
        audio,times=singing.run(args.audio,lines,words,report,args.extract)
        found+=audio
    grouped={}
    for f in found:
        grouped.setdefault(f.key,[]).append(f)
    changes={}
    checks=[]
    for w in words:
        items=grouped.get(w.key,[])
        if not items and not w.reason:
            continue
        if len(items)==1 and items[0].auto and w.key not in protected and w.base not in dictionary:
            changes[w.key]=items[0].kana
        checks.append(dict(row=w.row,offset=w.offset,base=w.base,reading=w.reading,
                         proposed=changes.get(w.key),seconds=times.get(w.key),
                         review=w.key not in changes and not (items and all(f.verified for f in items)),
                         evidence=[dict(note=f.note,kana=f.kana,url=f.url) for f in items] or [dict(note=w.reason)]))
    if args.output:
        if args.output.suffix.lower()!='.lrc':
            parser.error('请另存为 LRC。')
        lyrics.save_copy(args.output,rp.render(draft,words,changes),base,raw)
    pending_count=sum(1 for c in checks if c.get('review'))
    lrc_arg=str((args.output or args.source).resolve())
    aud_part=f' --audio "{args.audio.resolve()}"' if args.audio else ''
    gui_cmd=f'.\\runtime\\python.exe -X utf8 qt_ui\\shell.py --step lyrics --lyrics "{lrc_arg}"{aud_part}'
    print(json.dumps(dict(
        names=proofing.name_list(lines),
        checks=checks,
        warnings=warnings,
        pending_review_count=pending_count,
        manual_review_required=True,
        next_action='STOP_AND_ASK_USER',
        review_prompt=(
            f'注音扫描完成（待核对 {pending_count} 处，识别人名 {len(proofing.name_list(lines))} 个）。'
            '请先向用户汇报待核对词条并询问是否需要打开可视注音窗口手动修改与随听校对；如用户同意，请执行 gui_command。'
        ),
        gui_command=gui_cmd,
    ),ensure_ascii=False,indent=2))

if __name__=='__main__':
    main()
