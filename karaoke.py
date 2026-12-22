"""Shared timed LRC, libass preview and NicoKara template bridge."""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from imageio_ffmpeg import get_ffmpeg_exe
import layout
import lyrics
import main_kana
import hentaigana_font
from ruby_positions import ticks, format_tick


@dataclass(frozen=True)
class Line:
    number: int
    # Centiseconds, as in ASS. Empty runs are real pauses between tags.
    runs: tuple[tuple[int, int, str], ...]

    @property
    def start(self):
        return self.runs[0][0]

    @property
    def end(self):
        return self.runs[-1][1]

    @property
    def text(self):
        return ''.join(word for _, _, word in self.runs)


def parse_lrc(text):
    script = main_kana.mode_of(text)
    choices = main_kana.document_choices(text)
    pending, notes = [], []
    offset = re.search(r'(?im)^\s*\[offset:\s*([+-]?\d+)\s*\]', text)
    shift = round(int(offset[1]) / 10) if offset else 0
    for number, raw in enumerate(text.splitlines(), 1):
        if script:
            # Measure/wipe exactly what gets drawn; do not retime the syllables.
            raw = main_kana.project_row(raw, script, choices.get(number - 1)).raw
        raw = lyrics.WORD_TAG.sub('', raw.strip())
        if not raw or raw.startswith('@') or lyrics.META.fullmatch(raw):
            continue
        raw = lyrics.normalize_timed_line(raw, notes, number)
        tags = list(lyrics.TAG.finditer(raw))
        if not tags or tags[0].start():
            notes.append(f'第 {number} 行缺少起始时间，已跳过')
            continue
        parts = [(max(0, ticks(m[0]) - shift),
                  raw[m.end():tags[i+1].start() if i+1 < len(tags) else None])
                 for i, m in enumerate(tags)]
        if any(a[0] > b[0] for a, b in zip(parts, parts[1:])):
            raise ValueError(f'第 {number} 行时间倒退，请检查打轴')
        if len(parts) > 1 and parts[-1][1] and all(not w for _, w in parts[:-1]):
            # Standard repeated LRC line with multiple start tags.
            pending.extend((number, [(t, parts[-1][1])]) for t, _ in parts)
        else:
            pending.append((number, parts))
    pending.sort(key=lambda item: item[1][0][0])
    lines = []
    for i, (n, parts) in enumerate(pending):
        if not any(w.strip() for _, w in parts):
            continue
        if parts[-1][1]:
            t = parts[-1][0]
            nxt = next((p[0][0] for _, p in pending[i+1:] if p[0][0] > t), t+400)
            parts.append((min(t+400, nxt), ''))
            notes.append(f'第 {n} 行末尾时间为估算值')
        runs = tuple((a, b, w) for (a, w), (b, _) in zip(parts, parts[1:]) if w or a < b)
        if not runs or runs[0][0] >= runs[-1][1]:
            raise ValueError(f'第 {n} 行没有有效时长')
        lines.append(Line(n, runs))
    if not lines:
        raise ValueError('未找到有效时间轴，请在第 4 步保存逐字 LRC')
    return lines, notes


@dataclass(frozen=True)
class Style:
    font: str = 'Meiryo'
    size: int = 88
    outline: int = 4
    before: str = '#FFFFFF'
    after: str = '#52CDFF'
    edge: str = '#102445'
    fit: bool = True
    reading: str = 'none'


def _color(rgb):
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', rgb):
        raise ValueError('颜色应为 #RRGGBB')
    return '&H00' + rgb[5:7] + rgb[3:5] + rgb[1:3]


def _bgr(rgb):
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', rgb):
        raise ValueError('颜色应为 #RRGGBB')
    return '&H' + rgb[5:7] + rgb[3:5] + rgb[1:3] + '&'


_BRACKET_HARMONY_RE = re.compile(r'[（(]([^()（）\r\n]{1,60})[）)]')
_CREDIT_BRACKET_RE = re.compile(
    r'^(?:cv(?:\s*[:：.\u3002]|\s+)|c\.v\.|feat\.|ft\.|声[优優]\s*[:：\s]|ver\.|version\b|arr\.|prod\.|edit\b|mix\b)',
    re.IGNORECASE,
)


def bracket_harmony_spans(text):
    """Return sorted (start, end) char spans of non-credit parenthesized harmony segments."""
    spans = []
    for m in _BRACKET_HARMONY_RE.finditer(text or ''):
        inner = m.group(1).strip()
        if not inner or _CREDIT_BRACKET_RE.match(inner):
            continue
        spans.append((m.start(), m.end()))
    return spans


def _time(t):
    return f'{t//360000}:{t//6000%60:02}:{t//100%60:02}.{t%100:02}'


def windows(lines):
    for i, line in enumerate(lines):
        begin = max(0, line.start-150, lines[i-2].end if i >= 2 else 0)
        if begin > line.start:
            raise ValueError(f'第 {line.number} 行与前两行重叠，请调整时间或分轨')
        # Rows alternate. Release this row when its next preview begins, not
        # when the next lyric starts singing. Never cut a sung syllable short.
        end = line.end + 55
        if i + 2 < len(lines):
            end = min(end, max(line.end, lines[i+2].start - 150))
        yield begin, end


_ESCAPE = str.maketrans({'{':'｛', '}':'｝', '\\':'＼'})
READINGS = ('none', 'kana', 'romaji', 'both')


def _role_styles(settings, lines, notes):
    if settings is None:
        return {}, {}, None, {}
    if not isinstance(settings, dict) or settings.get('version') != 1:
        raise ValueError('声部配置需要 version 1')
    roles, assignments = settings.get('roles'), settings.get('assignments')
    if not isinstance(roles, list) or not isinstance(assignments, dict):
        raise ValueError('声部配置需要 roles 列表和 assignments 对象')
    colors = {}
    bgr_colors = {}
    for role in roles:
        key = role.get('id') if isinstance(role, dict) else None
        if not isinstance(key, str) or not key.strip() or key in colors:
            raise ValueError('声部 ID 为空或重复')
        if not all(isinstance(role.get(k), str) for k in ('before', 'after')):
            raise ValueError('声部需要扫前色和扫后色')
        colors[key] = (_color(role['after']), _color(role['before']))
        bgr_colors[key] = (_bgr(role['after']), _bgr(role['before']))

    inline_harmony = None
    inline_id = settings.get('inline_harmony_role')
    if inline_id is not None and inline_id != '':
        if not isinstance(inline_id, str) or inline_id not in bgr_colors:
            raise ValueError(f'局部括号和声引用了不存在的声部：{inline_id!r}')
        inline_harmony = bgr_colors[inline_id]

    # Keep external IDs and display names out of ASS syntax.
    known = {str(line.number) for line in lines}
    mapping, used, line_bgr = {}, {}, {}
    for number, key in assignments.items():
        if not isinstance(key, str) or key not in colors:
            raise ValueError(f'第 {number} 行引用了不存在的声部')
        if number not in known:
            notes.append(f'声部配置中原行号 {number} 未对应有效歌词，已忽略')
            continue
        if key not in used:
            used[key] = f'Singer{len(used)+1}'
        mapping[int(number)] = used[key]
        line_bgr[int(number)] = bgr_colors[key]
    return mapping, {alias: colors[key] for key, alias in used.items()}, inline_harmony, line_bgr


def _split_run_for_harmony(word, start_pos, dur, spans):
    """Split a single timed run across bracket_harmony_spans preserving exact centisecond sum."""
    end_pos = start_pos + len(word)
    cuts = [start_pos, end_pos]
    for s0, s1 in spans:
        if start_pos < s0 < end_pos:
            cuts.append(s0)
        if start_pos < s1 < end_pos:
            cuts.append(s1)
    cuts = sorted(set(cuts))

    pieces = []
    for c0, c1 in zip(cuts, cuts[1:]):
        sub = word[c0 - start_pos:c1 - start_pos]
        in_harm = any(s0 <= c0 and c1 <= s1 for s0, s1 in spans)
        pieces.append((sub, in_harm))
    if len(pieces) == 1:
        return [(pieces[0][0], dur, pieces[0][1])]

    # Give punctuation-only pieces like '(' attached to preceding 'た(' zero sweep time
    weights = [sum(1 for ch in sub if ch not in '()（） \t') for sub, _ in pieces]
    total_w = sum(weights)
    if total_w == 0:
        # Inter-phrase space + opening bracket: keep pause duration on non-harmony whitespace
        weights = [0 if in_h else max(1, len(sub)) for sub, in_h in pieces]
        total_w = sum(weights) or len(pieces)
        if sum(weights) == 0:
            weights = [1] * len(pieces)

    durs = []
    rem = dur
    rem_w = total_w
    for w in weights:
        if w == 0:
            d = 0
        elif rem_w <= w:
            d = rem
        else:
            d = round(rem * w / rem_w)
        durs.append(d)
        rem -= d
        rem_w -= w
    return [(sub, d, in_h) for (sub, in_h), d in zip(pieces, durs)]


def _main_ass(text):
    escaped = text.translate(_ESCAPE)
    if not hentaigana_font.contains(escaped):
        return escaped
    return "".join((r"{\fn" + hentaigana_font.FAMILY + "}" + run + r"{\fn}") if historic else run
                   for historic, run in hentaigana_font.shares(escaped))


def _render_karaoke_runs(line, begin, base_bgr, harmony_bgr):
    tags = []
    if line.start > begin:
        tags.append(r'{\k%d}' % (line.start - begin))
    spans = bracket_harmony_spans(line.text) if (harmony_bgr and harmony_bgr != base_bgr) else []
    if not spans:
        for a, b, word in line.runs:
            word = _main_ass(word)
            tags.append((r'{\kf%d}' if word else r'{\k%d}') % (b - a) + word)
        return tags

    cur_harm = False
    pos = 0
    for a, b, word in line.runs:
        dur = b - a
        if not word:
            tags.append(r'{\k%d}' % dur)
            continue
        for sub, sub_dur, is_harm in _split_run_for_harmony(word, pos, dur, spans):
            if is_harm != cur_harm:
                c_after, c_before = harmony_bgr if is_harm else base_bgr
                tags.append(r'{\1c%s\2c%s}' % (c_after, c_before))
                cur_harm = is_harm
            escaped = _main_ass(sub)
            tags.append(r'{\kf%d}%s' % (sub_dur, escaped))
        pos += len(word)
    if cur_harm:
        tags.append(r'{\1c%s\2c%s}' % base_bgr)
    return tags


def make_ass(text, style=Style(), *, singer_roles=None):
    if not 24 <= style.size <= 128 or not 0 <= style.outline <= 12:
        raise ValueError('字号范围 24–128，描边范围 0–12')
    if not style.font.strip() or re.search(r'[,\r\n{}]', style.font):
        raise ValueError('字体名无效')
    lines, notes = parse_lrc(text)
    by_line, role_colors, inline_harmony, line_bgr = _role_styles(singer_roles, lines, notes)
    default_bgr = (_bgr(style.after), _bgr(style.before))
    if style.reading not in READINGS:
        raise ValueError('注音模式无效')
    guides = {}
    if style.reading != 'none':
        from dual_ruby import build_dual_ruby
        guides = {r.row:r for r in build_dual_ruby(text)}
    font = layout._find_font(style.font, 'Regular', style.size)
    has_hentaigana = any(hentaigana_font.contains(line.text) for line in lines)
    if has_hentaigana and not hentaigana_font.PATH.is_file():
        raise ValueError("缺少 NINJAL 变体假名字库，无法生成可正确显示的 ASS")
    if has_hentaigana:
        import ass_ruby
        ass_font, ass_height = ass_ruby._metrics(style.font)
    if not font:
        notes.append('找不到所选字体，宽度仅按全角估算，请核对预览')
    result = [f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Song,{style.font},{style.size},{_color(style.after)},{_color(style.before)},{_color(style.edge)},&H70000000,0,0,0,0,100,100,0,0,1,{style.outline},1,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"""]
    if guides or role_colors:
        main = next(line for line in result[0].splitlines() if line.startswith('Style: Song,'))
        styles = [main.replace('Style: Song,',f'Style: {name},',1) for name in ('Kana','Romaji')] if guides else []
        for alias, (after, before) in role_colors.items():
            fields = main.split(',')
            fields[0], fields[3], fields[4] = 'Style: '+alias, after, before
            styles.append(','.join(fields))
        result[0] = result[0].replace(main, '\n'.join([main,*styles]))
    for i, (line, (begin, end)) in enumerate(zip(lines, windows(lines))):
        if has_hentaigana and hentaigana_font.contains(line.text):
            width = ass_ruby.main_width(line.text.translate(_ESCAPE), ass_font, ass_height) * style.size
        else:
            width = font.getlength(line.text) if font else len(line.text)*style.size
        size = style.size
        safe = 1728 - 2*style.outline
        if width > safe:
            if style.fit:
                size = max(24, int(size * safe / width))
            reason = '可能超宽，请拆行' if width*size/style.size > safe else f'已缩至 {size}'
            notes.append(f'第 {line.number} 行 {line.start/100:.2f}s · {reason}')
        y = 795 + i%2*155
        if line.number in guides:
            guide = guides[line.number]
            offset = round(size*.55)+20
            y = 895 - (1-i%2)*(2*round(style.size*.55)+102)
            if style.reading in ('kana','both'):
                from ass_ruby import positions
                for x, dy, fs, stretch, kana in positions(guide, line.text, style.font,
                                                         size, style.outline, _ESCAPE, notes):
                    pos = r'{\an5\pos(%g,%d)\fs%d\fscx%d\bord2\shad0\1c&HFFFFFF&}' % (x,y-dy,fs,stretch)
                    result.append(f'Dialogue: 1,{_time(begin)},{_time(end)},Kana,,0,0,0,,{pos}{kana.translate(_ESCAPE)}')
            if style.reading in ('romaji','both') and guide.full_romaji.strip():
                label, top = guide.full_romaji, y+offset
                scale = font.getlength(label)/style.size if font else len(label)
                subsize = min(44, max(22, size//2), int(safe/max(1,scale)))
                if subsize < 22:
                    notes.append(f'第 {line.number} 行注音过长，请复核')
                pos = r'{\an5\pos(960,%d)\fs%d\bord2\1c&HFFFFFF&}' % (top, max(16,subsize))
                result.append(f'Dialogue: 1,{_time(begin)},{_time(end)},Romaji,,0,0,0,,{pos}{label.translate(_ESCAPE)}')
        tags = [r'{\an5\pos(960,%d)\fs%d}' % (y, size)]
        base_bgr = line_bgr.get(line.number, default_bgr)
        tags.extend(_render_karaoke_runs(line, begin, base_bgr, inline_harmony))
        name = by_line.get(line.number, 'Song')
        result.append(f'Dialogue: 0,{_time(begin)},{_time(end)},{name},,0,0,0,,{"".join(tags)}')
    if has_hentaigana:
        result[0] = result[0].replace("[Events]", hentaigana_font.ass_embedding() + "[Events]", 1)
        result[0] = result[0].replace("[Script Info]\n", "[Script Info]\n" + hentaigana_font.ass_license(), 1)
    return '\n'.join(result)+'\n', notes


def write_ass(lrc, out, style=Style(), *, singer_roles=None, main_script=None):
    draft = lyrics.read_draft(lrc, main_script=main_script)[0]
    data, notes = make_ass(draft, style, singer_roles=singer_roles)
    out = Path(out)
    if out.suffix.lower() != '.ass':
        raise ValueError('请指定 .ass 文件')
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8-sig') as f:
        f.write(data)
    return notes


def ffmpeg(args, cwd, timeout=45):
    p = subprocess.run([get_ffmpeg_exe(), '-hide_banner', '-nostdin', '-v', 'error', '-n', *args],
                       cwd=cwd, capture_output=True, timeout=timeout,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if p.returncode:
        raise RuntimeError(p.stderr.decode('utf8', 'replace')[-1000:] or 'FFmpeg 出错')
    return p.stdout


def preview(ass, video='', seconds=0., count=24):
    if not 0 <= seconds < 36000 or not 1 <= count <= 60:
        raise ValueError('预览位置或帧数无效')
    with TemporaryDirectory() as tmp:
        Path(tmp, 'song.ass').write_text(ass, encoding='utf-8')
        source = (['-ss', str(seconds), '-i', str(Path(video).resolve(strict=True))] if video
                  else ['-f', 'lavfi', '-i', 'color=c=0x183257:s=960x540:r=12'])
        vf = (f'fps=12,settb=1/1000,setpts=PTS+{round(seconds*1000)},'
              'scale=960:540:force_original_aspect_ratio=decrease,ass=song.ass,pad=960:540:(ow-iw)/2:(oh-ih)/2,'
              'setsar=1,setpts=PTS-STARTPTS')
        raw = ffmpeg([*source, '-an', '-sn', '-vf', vf, '-frames:v', str(count),
                      '-fps_mode', 'passthrough', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], tmp)
        if not raw:
            raise ValueError('该位置没有画面，请检查视频时长')
        return raw



def nico_copy(template, lrc, video, audio, output):
    """Clone a populated single-lyric N3 template without modifying the input."""
    import styles
    source, lrc, video, audio = (Path(p).resolve(strict=True) for p in (template, lrc, video, audio))
    if not all(p.is_file() for p in (source, lrc, video, audio)):
        raise ValueError('请选择模板、逐字 LRC、背景和音频')
    out = Path(output).resolve()
    project, original = styles._read_project(source)
    info = project['SourceInfo']
    main, *extra = project['SourceLyricsInfos']
    if any(x.get('LineInfos') or x.get('SourceLyricsPath') for x in extra):
        raise ValueError('当前支持单歌词轨，请先复制一份仅含主歌词的模板')
    if any(x.get('LineInfos') for x in project.get('TitleInfos', [])):
        raise ValueError('请先清除模板内的独立标题，防止携带旧曲信息')
    if not info.get('SoundTrackList'):
        raise ValueError('需使用带外部音轨的模板')
    text = lyrics.read_draft(lrc)[0]
    lines, notes = parse_lrc(text)
    if any(hentaigana_font.contains(line.text) for line in lines):
        raise ValueError("外部 NicoKara .n3proj 尚未验证变体假名；请使用内置 Nico 渲染或导出 ASS。")
    if any('跳过' in note for note in notes):
        raise ValueError('有歌词缺少起始时间，请先修正后再生成工程')
    rows = main['LineInfos']
    exemplar = next((r for r in rows if r['Kind']==1 and r['LyricsCharInfos']), None)
    if not exemplar:
        raise ValueError('模板需包含至少一行已打轴的歌词')
    raw = text.splitlines()
    if (main_kana.mode_of(text)
            or [r['Raw'] for r in rows if r['Kind']==1] != [raw[l.number-1] for l in lines]
            or re.search(r'(?im)^\s*\[offset:', text)):
        font, layout_id = layout.primary(project)
        separator = next((r for r in rows if r['Kind']==2), exemplar)
        new_rows = []
        for i, (line, (begin, end)) in enumerate(zip(lines, windows(lines))):
            if i and i % 2 == 0:
                br = deepcopy(separator)
                br.update(Kind=2, Raw='', Guid=str(uuid4()), LyricsCharInfos=[], LayoutIndex=-1,
                          ShowBeginTime=-1, ShowEndTime=-1)
                new_rows.append(br)
            row = deepcopy(exemplar)
            chars, parts = [], []
            for a, b, word in line.runs:
                parts.append(format_tick(a)+word)
                for j, char in enumerate(word):
                    chars.append(dict(Kind=0, Char=char, BeginTime=a*10 if j==0 else -1,
                                      EndTime=b*10 if j+1==len(word) else -1,
                                      FontIndex=font, IsRuby=False))
            row.update(Kind=1, Guid=str(uuid4()), Raw=''.join(parts)+format_tick(line.end),
                       LyricsCharInfos=chars, LayoutIndex=layout_id, ShowBeginTime=10*begin, ShowEndTime=10*end)
            new_rows.append(row)
        main['LineInfos'] = new_rows
        notes.append('已按双行重新排版，请在 NicoKara 中复核分页、注音与提示点')
    def relative(p):
        try:
            return os.path.relpath(p, out.parent)
        except ValueError:
            return str(p)

    main.update(SourceLyricsPath=str(lrc), SourceLyricsRelativePath=relative(lrc),
                SourceLyricsLastModified=datetime.fromtimestamp(lrc.stat().st_mtime).astimezone().isoformat(),
                AtTagsForSave=main_kana.nico_tags(text, notes))
    track = info['SoundTrackList'][0]
    track.update(Path=str(audio), RelativePath=relative(audio), AudioStreamIndex=0, Name=None, Guid=str(uuid4()))
    info.update(SourceKind=0, MoviePath=str(video), MovieRelativePath=relative(video), MoviePlusSound=False,
                ImagePath=None, ImageRelativePath=None, SoundPath=None, SoundTrackList=[track])
    dest = out.with_suffix('.mp4')
    if dest.exists() or dest in (video, audio):
        raise FileExistsError(f'模板的预定视频输出路径已占用，请换工程名：{dest}')
    project.update(DestPath=str(dest), Guid=str(uuid4()))
    out.parent.mkdir(parents=True, exist_ok=True)
    styles._save_copy(source, out, project, original)
    return notes


def _format_sub_time(sec: float, *, sep: str = ',') -> str:
    ms = max(0, int(round(float(sec) * 1000.0)))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, frac = divmod(rem, 1000)
    return f'{h:02d}:{m:02d}:{s:02d}{sep}{frac:03d}'


def _caption_lines_from_lrc(lrc_text: str, *, reading: str = 'none') -> list[tuple[float, float, str]]:
    if reading not in READINGS:
        raise ValueError(f'不支持的注音模式：{reading!r}（可选 {", ".join(READINGS)}）')
    lines, _notes = parse_lrc(lrc_text)
    if not lines:
        raise ValueError('未找到已打轴的歌词行。')
    guides: dict[int, object] = {}
    if reading != 'none':
        import dual_ruby
        guides = {r.row: r for r in dual_ruby.build_dual_ruby(lrc_text)}
    out: list[tuple[float, float, str]] = []
    for ln in lines:
        start_s = ln.start / 100.0
        end_s = max(start_s + 0.1, ln.end / 100.0)
        body = ln.text.strip()
        if not body:
            continue
        if reading == 'none' or ln.number not in guides:
            caption = body
        else:
            guide = guides[ln.number]
            parts: list[str] = []
            fk = getattr(guide, 'full_kana', '').strip()
            fr = getattr(guide, 'full_romaji', '').strip()
            if reading in ('kana', 'both') and fk and fk != body:
                parts.append(fk)
            parts.append(body)
            if reading in ('romaji', 'both') and fr:
                parts.append(fr)
            caption = '\n'.join(parts)
        out.append((start_s, end_s, caption))
    return out


def make_srt(lrc_text: str, *, reading: str = 'none') -> str:
    """Convert timed LRC text into standard UTF-8 SubRip (.srt) subtitles."""
    blocks: list[str] = []
    for idx, (s0, s1, cap) in enumerate(_caption_lines_from_lrc(lrc_text, reading=reading), 1):
        blocks.append(f'{idx}\n{_format_sub_time(s0, sep=",")} --> {_format_sub_time(s1, sep=",")}\n{cap}\n')
    return '\n'.join(blocks)


def make_vtt(lrc_text: str, *, reading: str = 'none') -> str:
    """Convert timed LRC text into standard UTF-8 WebVTT (.vtt) subtitles."""
    blocks = ['WEBVTT\n']
    for s0, s1, cap in _caption_lines_from_lrc(lrc_text, reading=reading):
        blocks.append(f'{_format_sub_time(s0, sep=".")} --> {_format_sub_time(s1, sep=".")}\n{cap}\n')
    return '\n'.join(blocks)


def _write_subtitle_file(lrc_path, output_path, content: str, *, overwrite: bool = False) -> Path:
    from atomic_files import write_text_atomic

    out = Path(output_path).resolve()
    if out.exists() and not overwrite:
        raise FileExistsError(f'目标文件已存在，请更换文件名：{out}')
    write_text_atomic(out, content)
    return out


def write_srt(lrc_path, output_path, *, reading: str = 'none', overwrite: bool = False) -> Path:
    text = lyrics.read_draft(lrc_path)[0]
    return _write_subtitle_file(lrc_path, output_path, make_srt(text, reading=reading), overwrite=overwrite)


def write_vtt(lrc_path, output_path, *, reading: str = 'none', overwrite: bool = False) -> Path:
    text = lyrics.read_draft(lrc_path)[0]
    return _write_subtitle_file(lrc_path, output_path, make_vtt(text, reading=reading), overwrite=overwrite)


def _fmt_chapter_time(sec: float) -> str:
    whole = max(0, int(round(float(sec))))
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


def build_description_timestamps(
    lrc_text: str,
    *,
    min_gap_sec: float = 10.0,
    interlude_gap_sec: float = 4.0,
    max_entries: int = 36,
    include_all_lines: bool = False,
) -> str:
    """Build clickable Bilibili / YouTube description timestamps from timed LRC."""
    lines, _ = parse_lrc(lrc_text)
    if not lines:
        raise ValueError('未找到已打轴的歌词行。')
    rows: list[str] = []
    last_mark = -1e9
    prev_end = 0.0
    for idx, ln in enumerate(lines):
        body = ln.text.strip()
        if not body or lyrics.CREDIT.match(body):
            prev_end = max(prev_end, ln.end / 100.0)
            continue
        start_s = ln.start / 100.0
        gap = start_s - prev_end
        pick = (
            include_all_lines
            or not rows
            or gap >= float(interlude_gap_sec)
            or (start_s - last_mark) >= float(min_gap_sec)
        )
        if pick:
            rows.append(f'{_fmt_chapter_time(start_s)} {body}')
            last_mark = start_s
            if len(rows) >= max(1, int(max_entries)):
                break
        prev_end = max(prev_end, ln.end / 100.0)
    return '\n'.join(rows) + ('\n' if rows else '')


def main():
    parser = argparse.ArgumentParser(description='歌紡ぎ · 逐字字幕与模板复制')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('ass', 'nico', 'preview', 'srt', 'vtt', 'timestamps'):
        cmd = sub.add_parser(name)
        cmd.add_argument('lrc')
        if name != 'timestamps':
            cmd.add_argument('out')
        if name == 'nico':
            for flag in ('template', 'video', 'audio'):
                cmd.add_argument('--'+flag, required=True)
        elif name in ('srt', 'vtt'):
            cmd.add_argument('--reading', choices=READINGS, default='none')
            cmd.add_argument('--overwrite', action='store_true')
        elif name == 'timestamps':
            cmd.add_argument('--min-gap', type=float, default=10.0)
            cmd.add_argument('--all-lines', action='store_true')
        else:
            cmd.add_argument('--font', default=Style.font)
            cmd.add_argument('--size', type=int, default=Style.size)
            cmd.add_argument('--outline', type=int, default=Style.outline)
            for key in ('before', 'after', 'edge'):
                cmd.add_argument('--'+key, default=getattr(Style, key))
            cmd.add_argument('--reading', choices=READINGS, default='none')
            cmd.add_argument('--no-fit', action='store_true')
            cmd.add_argument('--singer-roles', type=Path, help='按原歌词行号分配声部颜色的 JSON')
            if name == 'preview':
                cmd.add_argument('--video', default='')
                cmd.add_argument('--seconds', type=float, default=0)
    args = parser.parse_args()
    if args.command == 'timestamps':
        txt = build_description_timestamps(
            lyrics.read_draft(args.lrc)[0],
            min_gap_sec=args.min_gap,
            include_all_lines=args.all_lines,
        )
        print(txt, end='')
        return
    if args.command == 'srt':
        out_p = write_srt(args.lrc, args.out, reading=args.reading, overwrite=args.overwrite)
        print(json.dumps({'path': str(out_p), 'warnings': []}, ensure_ascii=False))
        return
    if args.command == 'vtt':
        out_p = write_vtt(args.lrc, args.out, reading=args.reading, overwrite=args.overwrite)
        print(json.dumps({'path': str(out_p), 'warnings': []}, ensure_ascii=False))
        return
    if args.command == 'nico':
        notes = nico_copy(args.template, args.lrc, args.video, args.audio, args.out)
    else:
        style = Style(args.font, args.size, args.outline, args.before, args.after, args.edge, not args.no_fit, args.reading)
        roles = json.loads(args.singer_roles.read_text(encoding='utf-8-sig')) if args.singer_roles else None
        if args.command == 'ass':
            notes = write_ass(args.lrc, args.out, style, singer_roles=roles)
        else:
            from PIL import Image
            data, notes = make_ass(lyrics.read_draft(args.lrc)[0], style, singer_roles=roles)
            frame = preview(data, args.video, args.seconds, 1)
            with Path(args.out).open('xb') as f:
                Image.frombytes('RGB', (960, 540), frame).save(f, 'PNG')
    print(json.dumps({'path': str(Path(args.out).resolve()), 'warnings': notes}, ensure_ascii=False))


if __name__ == '__main__':
    main()
