import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

import karaoke as k
import delivery


class KaraokeTest(unittest.TestCase):
    def test_harmony_prefix_and_reversed_space_preserve_lyrics(self):
        raw = '([00:01:00]Wow)[00:02:00]\n[00:03:00]空[00:03:85] [00:03:77]へ[00:04:00]'
        lines, notes = k.parse_lrc(raw)
        self.assertEqual([line.text for line in lines], ['(Wow)', '空 へ'])
        self.assertEqual(lines[1].runs, ((300,377,'空 '),(377,400,'へ')))
        self.assertIn('空格时间倒退', notes[0])
        with self.assertRaisesRegex(ValueError, '时间倒退'):
            k.parse_lrc(raw.replace('85] ', '85]山'))

    def setUp(self):
        tmp = TemporaryDirectory(prefix='歌 紡ぎ [test]')
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.lrc = self.d/'歌.lrc'
        self.lrc.write_text('[00:00:10]空[00:00:50]へ[00:00:93]\n@Ruby1=空,そら', encoding='utf8')
        self.ass = self.d/'歌.ass'
        k.write_ass(self.lrc, self.ass)

    def test_kf_offset_pauses_metadata_and_overwrite(self):
        ass, notes = k.make_ass('[offset:+100]\n[00:01.10]夢<00:01.30><00:01.50>見[00:02.10]\n@Ruby1=夢,ゆめ')
        self.assertIn(r'{\k100}{\kf20}夢{\k20}{\kf60}見', ass)
        self.assertNotIn('@Ruby', ass)
        self.assertFalse(notes)
        with self.assertRaises(FileExistsError):
            k.write_ass(self.lrc,self.ass)
        with self.assertRaises(ValueError):
            k.parse_lrc('[00:03.00]a[00:01.00]')

    def test_role_colors_use_original_lines(self):
        text = '[ti:test]\n[00:00.00]空[00:01.00]\n\n[00:03.00]空[00:04.00]\n@Ruby1=空,そら'
        roles = dict(version=1, roles=[dict(id='duet', name='合唱', before='#112233', after='#FEDCBA')],
                     assignments={'4':'duet', '8':'duet'})
        style = k.Style(reading='both')
        normal, _ = k.make_ass(text, style)
        colored, notes = k.make_ass(text, style, singer_roles=roles)
        self.assertIn('&H00BADCFE,&H00332211', colored)
        self.assertTrue(any('原行号 8' in note for note in notes))
        self.assertEqual(colored.count(',Singer1,,'), 1)
        self.assertIn(',Song,,', colored)
        events = lambda data: [row for row in data.splitlines() if row.startswith('Dialogue:')]
        self.assertEqual(events(colored.replace(',Singer1,,', ',Song,,')), events(normal))

    def test_role_invalid_config_and_repeat(self):
        text = '[00:00.00][00:10.00]風'
        role = dict(id='a', before='#FFFFFF', after='#FF0000')
        settings = dict(version=1, roles=[role], assignments={'1':'a'})
        ass, _ = k.make_ass(text, singer_roles=settings)
        self.assertEqual(ass.count(',Singer1,,'), 2)
        for bad in (dict(roles=[role,role]), dict(roles=[dict(role,before='bad')]),
                    dict(assignments={'1':'unknown'}), dict(version=2)):
            with self.assertRaises(ValueError):
                k.make_ass(text, singer_roles={**settings,**bad})

    def test_fit_and_repeated_lrc(self):
        ass, notes = k.make_ass('[00:00.00][00:10.00]'+'夏'*32)
        self.assertEqual(ass.count('Dialogue:'),2)
        self.assertTrue(any('缩至' in n for n in notes))
        self.assertIn('0:00:08.50',ass)
        with self.assertRaises(ValueError):
            k.make_ass('[00:00]a[00:05]\n[00:01]b[00:07]\n[00:03]c[00:09]')

    def test_sweep_changes_pixels_with_preroll(self):
        from PIL import Image
        ass, _ = k.make_ass('[00:02]歌声[00:03]', k.Style(before='#FFFFFF',after='#FF0000'))
        def red(t):
            frame = k.preview(ass, seconds=t, count=1)
            img = Image.frombytes('RGB',(960,540),frame)
            return sum(r>170 and g<80 for r,g,b in img.crop((360,350,600,450)).get_flattened_data())
        self.assertEqual(red(1),0)
        self.assertLess(0, red(2.5))
        self.assertLess(red(2.5), red(3.1))

    def test_readings(self):
        ass, _ = k.make_ass('[00:01]空[00:02]\n@Ruby1=空,そら', k.Style(reading='both'))
        self.assertIn('そら', ass)
        self.assertIn('sora', ass)
        self.assertEqual(ass.count('Dialogue: 1'),2)
        self.assertIn(r'{\kf100}空',ass)

    def test_positioned_ruby_and_shared_export(self):
        import dual_ruby
        import re
        text = ('[00:01]あ[00:02]空[00:03]へ [00:04]空門[00:05]の[00:06]\n'
                '@Ruby1=空,そら\n@Ruby2=空門,そらかど')
        for data in (k.make_ass(text,k.Style(reading='both'))[0],dual_ruby.export_dual_ass(text)):
            kana = [e for e in data.splitlines() if ',Kana,,' in e]
            self.assertEqual([e.split('}')[-1] for e in kana],['そら','そらかど'])
            x = [float(re.search(r'\\pos\(([\d.]+)',e)[1]) for e in kana]
            self.assertTrue(x[0]<960<x[1])
            self.assertEqual(data.count(',Romaji,,'),1)
            self.assertIn(r'{\kf100}空{\kf100}へ {\kf100}空門',data)
        self.assertNotIn(',Kana,,',k.make_ass(text,k.Style(reading='romaji'))[0])
        self.assertNotIn(',Kana,,',dual_ruby.export_dual_ass('あいうえお'))
        self.assertIn(',Kana,,',dual_ruby.export_dual_ass('空へ\n@Ruby1=空,そら'))

    def test_ruby_okurigana_and_timed_override(self):
        text = ('[00:01]食べる[00:02] 今日[00:03]\n[00:04]今日[00:05]\n'
                '@Ruby1=食べる,たべる\n@Ruby2=今日,きょう,,[00:04]\n@Ruby3=今日,こんにち,[00:04]')
        ass,notes = k.make_ass(text,k.Style(reading='kana'))
        self.assertEqual([e.split('}')[-1] for e in ass.splitlines() if ',Kana,,' in e],
                         ['た','きょう','こんにち'])
        self.assertNotIn(',Romaji,,',ass)
        self.assertFalse(any('分词' in m for m in notes))

    def test_ruby_render_geometry(self):
        import numpy as np
        text = '[00:00]ああ夏ああああ夏ああ[00:02]\n@Ruby1=夏,なつ'
        for font in ('Meiryo','MS Gothic','Yu Gothic'):
            if not k.layout._find_font(font,'Regular',88):
                continue
            ass,_=k.make_ass(text,k.Style(font=font,reading='kana'))
            frame = np.frombuffer(k.preview(ass,count=1),dtype=np.uint8).reshape(540,960,3)
            top = frame[260:328,:,0] > 180
            body = frame[329:373,:,0] > 180
            xs=np.flatnonzero(body.any(axis=0))
            width=(xs[-1]-xs[0])/10
            for side in (-1,1):
                pts=np.flatnonzero(top.any(axis=0))
                pts=pts[(pts-480)*side>0]
                center=(pts[0]+pts[-1])/2
                self.assertLess(abs(center-480-side*width*2.5),4, font)

    def test_stem_gain(self):
        import numpy as np
        from backing_vocals import _stem_gain
        x = np.array([.5,-.8],np.float32)
        self.assertEqual(_stem_gain(x),1)
        gain = _stem_gain(x,x*2)
        self.assertAlmostEqual(float(abs(x*2*gain).max()),.99,places=5)

    def test_backend_fallback(self):
        import ort_backend
        from unittest.mock import patch, MagicMock
        ort=MagicMock()
        ort.get_available_providers.return_value=['DmlExecutionProvider','CPUExecutionProvider']
        dml,cpu=MagicMock(),MagicMock()
        dml.get_providers.return_value=['DmlExecutionProvider','CPUExecutionProvider']
        cpu.get_providers.return_value=['CPUExecutionProvider']
        ort.InferenceSession.side_effect=[dml,cpu]
        compute=MagicMock(side_effect=[RuntimeError('unavailable'),42])
        with patch.object(ort_backend,'runtime',return_value=ort):
            self.assertEqual(ort_backend.infer('demo','auto',None,lambda *_:None,compute),42)
        self.assertEqual([c.args[1] for c in compute.call_args_list],['DirectML','CPU'])
        self.assertEqual(ort_backend.candidates('auto',['AzureExecutionProvider']),['CPUExecutionProvider'])

    def test_template(self):
        template = self.d/'base.n3proj'
        size = dict(Size=48,Reference=1080)
        data = dict(LyricsFonts=[dict(FontInfos=[dict(CharSize=size,EdgeSize=size)],
                                      BrushInfos=[dict(SelectedBrushTypeIndex=0)]*8)],
                    LyricsLayouts=[{}], SourceInfo=dict(SoundTrackList=[{}]),
                    SourceLyricsInfos=[dict(LineInfos=[dict(Kind=1,Raw='old',LyricsCharInfos=[{}])])])
        with ZipFile(template,'w') as z:
            z.writestr('0',json.dumps(data))
            z.writestr('other',b'keep')
        original = template.read_bytes()
        out = self.d/'copy.n3proj'
        v, a = self.d/'v.mp4', self.d/'a.wav'
        v.touch()
        a.touch()
        k.nico_copy(template,self.lrc,v,a,out)
        self.assertEqual(template.read_bytes(), original)
        with ZipFile(out) as z:
            self.assertEqual(z.read('other'),b'keep')
            obj = json.loads(z.read('0'))
        main = obj['SourceLyricsInfos'][0]
        self.assertEqual(main['AtTagsForSave'],'@Ruby1=空,そら')
        self.assertEqual(main['LineInfos'][0]['LyricsCharInfos'][-1]['EndTime'],930)
        self.assertEqual(obj['SourceInfo']['MovieRelativePath'],v.name)
        self.assertEqual(obj['SourceInfo']['SoundTrackList'][0]['RelativePath'],a.name)

    def media(self):
        v = self.d/'v.mp4'
        k.ffmpeg(['-f','lavfi','-i','color=blue:s=640x360:r=60:d=1','-c:v','libx264',v.name], self.d)
        tracks = {}
        for i, key in enumerate(delivery.VERSIONS):
            tracks[key] = self.d/(key+'.flac')
            k.ffmpeg(['-f','lavfi','-i',f'sine=f={400+i*200}:d=1',tracks[key].name], self.d)
        return v,tracks

    def test_delivery(self):
        v, tracks = self.media()
        def digest(path, stream):
            return k.ffmpeg(['-i',str(path),'-map','0:'+stream,'-c','copy','-f','hash','-'], self.d)
        direct = delivery.deliver(v, tracks, self.d/'clean')
        for key,a in tracks.items():
            result = direct['karaoke_'+key]
            self.assertEqual(digest(result,'v'),digest(v,'v'))
            self.assertEqual(digest(result,'a'),digest(a,'a'))
        with self.assertRaises(FileExistsError):
            delivery.deliver(v, tracks, self.d/'clean')
        versions = delivery.deliver(v, tracks, self.d/'sub', ass=self.ass, fmt='mp4',
                                    sync=dict(target_path=tracks['off'],offset_sec=.1,applied_gain_db=-2))
        videos = {digest(p,'v') for p in versions.values()}
        self.assertEqual(len(videos),1)
        self.assertNotIn(digest(v,'v'),videos)
        self.assertEqual(len({digest(p,'a') for p in versions.values()}),3)
        frames = k.ffmpeg(['-i',next(iter(versions.values())),'-map','0:v','-f','framemd5','-'],self.d)
        self.assertEqual(len([r for r in frames.splitlines() if r and not r.startswith(b'#')]),60)

    def test_stream_duration_not_container_duration(self):
        source = self.d/'two_streams.mp4'
        k.ffmpeg(['-f','lavfi','-i','color=blue:s=320x180:r=60:d=1',
                  '-f','lavfi','-i','sine=d=0.25','-c:v','libx264','-c:a','aac',source.name],self.d)
        video, audio = delivery.stream_ends(source,['Video','Audio'])
        self.assertAlmostEqual(video,1,places=2)
        self.assertAlmostEqual(audio,.25,places=2)
        with self.assertRaisesRegex(ValueError,'容差'):
            delivery.deliver(source,{'on':source},self.d/'out')

    def test_mismatch_and_cancel(self):
        v,tracks = self.media()
        out = self.d/'exports'
        with self.assertRaises(InterruptedError):
            delivery.deliver(v,tracks,out,cancelled=lambda:True)
        short = self.d/'short.wav'
        k.ffmpeg(['-f','lavfi','-i','sine=d=0.2',short.name],self.d)
        with self.assertRaisesRegex(ValueError,'容差'):
            delivery.deliver(v,dict(on=short),out)
        self.assertEqual(list(out.iterdir()),[])

    def test_inline_bracket_harmony_split_and_pixel_colors(self):
        import numpy as np
        text = (
            '[00:01.00]秘[00:01.40]め[00:01.80]続[00:02.20]け[00:02.60]た('
            '[00:03.60]見[00:04.00]つ[00:04.40]け[00:04.80]て)[00:05.20]\n'
            '[00:06.00]空門蒼(CV.高森奈津美)[00:08.00]\n'
            '[00:09.00]君[00:09.50](ずっと)[00:10.50]歩[00:11.00]く[00:11.50]\n'
        )
        roles = {
            'version': 1,
            'roles': [
                {'id': 'lead', 'name': '主唱', 'before': '#FFFFFF', 'after': '#52CDFF'},
                {'id': 'harmony', 'name': '和声', 'before': '#F3E8FF', 'after': '#C084FC'},
            ],
            'assignments': {},
            'inline_harmony_role': 'harmony',
        }
        ass, notes = k.make_ass(text, k.Style(before='#FFFFFF', after='#52CDFF'), singer_roles=roles)
        self.assertFalse(notes)
        dlg_lines = [ln for ln in ass.splitlines() if ln.startswith('Dialogue: 0,')]
        self.assertEqual(len(dlg_lines), 3)
        # Line 1: lead 'た' gets full 100cs, '(' switches to purple harmony with 0cs, '(見つけて)' sweeps purple
        self.assertIn(r'{\kf100}た{\1c&HFC84C0&\2c&HFFE8F3&}{\kf0}({\kf40}見', dlg_lines[0])
        # Line 2: (CV.高森奈津美) is credit metadata -> MUST NOT trigger harmony color
        self.assertNotIn(r'\1c&HFC84C0&', dlg_lines[1])
        # Line 3: trailing '歩く' resets back to sky-blue lead color after '(ずっと)'
        self.assertIn(r'{\1c&HFC84C0&\2c&HFFE8F3&}{\kf100}(ずっと){\1c&HFFCD52&\2c&HFFFFFF&}{\kf50}歩', dlg_lines[2])

        # Real libass pixel verification on Line 1 at t=5.4s (both lead & harmony swept)
        frame = np.frombuffer(k.preview(ass, seconds=5.4, count=1), dtype=np.uint8).reshape(540, 960, 3)
        # Line 1 is at y=795 -> half-res 397 (check 340..440), left=lead(blue), right=harmony(purple)
        left = frame[340:440, 200:470]
        right = frame[340:440, 480:760]
        l_blue = int(((left[:, :, 2] > 180) & (left[:, :, 1] > 150) & (left[:, :, 0] < 130)).sum())
        l_purp = int(((left[:, :, 2] > 180) & (left[:, :, 0] > 150) & (left[:, :, 1] < 160)).sum())
        r_blue = int(((right[:, :, 2] > 180) & (right[:, :, 1] > 150) & (right[:, :, 0] < 130)).sum())
        r_purp = int(((right[:, :, 2] > 180) & (right[:, :, 0] > 150) & (right[:, :, 1] < 160)).sum())
        self.assertGreater(l_blue, 200)
        self.assertEqual(l_purp, 0)
        self.assertEqual(r_blue, 0)
        self.assertGreater(r_purp, 200)

        # Invalid inline_harmony_role rejected loudly
        bad = dict(roles, inline_harmony_role='nonexistent')
        with self.assertRaises(ValueError):
            k.make_ass(text, singer_roles=bad)


if __name__ == '__main__':
    unittest.main()
