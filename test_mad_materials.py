"""Regression coverage for folder intake, timing and portable MP4 export."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from contextlib import contextmanager
from atomic_files import retry_windows_lock
import unittest
import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parent/'mad'))
import assets
import engine
import project_ir
import render
import workflow
from imageio_ffmpeg import count_frames_and_secs


@contextmanager
def material_directory():
    tmp = TemporaryDirectory()
    try:
        yield tmp.name
    finally:
        retry_windows_lock(tmp.cleanup)


class MaterialTests(unittest.TestCase):
    def test_black_ranges_keep_numbering_and_allow_brief_flashes(self):
        mask = [True]*3 + [False]*30 + [True]*2 + [False]*3 + [True]*6
        self.assertEqual(engine.black_ranges(mask), [[0, 3], [38, 44]])
        shots = [dict(start=a, end=b) for a, b in ((0,40),(40,43),(50,90),(90,150))]
        marked = engine.mark_black_ranges(shots, [[0,3],[38,44],[108,118]])
        self.assertEqual(marked[0]['clean_span'], (7,34))
        self.assertIsNone(marked[1]['clean_span'])
        self.assertEqual(marked[2], shots[2])
        self.assertEqual(marked[3]['clean_span'], (122,150))
        self.assertTrue(all('clean_span' not in s for s in shots))

    def test_fade_to_black_upgrades_old_cache_without_changing_locks(self):
        from unittest.mock import patch
        with material_directory() as temp:
            root = Path(temp)
            audio, video = root/'song.wav', root/'fade.mp4'
            engine.media(['-f','lavfi','-i','sine=duration=4',audio])
            engine.media(['-f','lavfi','-i','color=white:s=320x180:r=24:d=5',
                          '-vf','fade=out:st=2.5:d=0.5',video])
            job = dict(audio=str(audio), output=str(root/'out'), assets=[assets.suggest(video)])
            media = root/'out'/'media'
            media.mkdir(parents=True)
            proxy = engine.prepare(video, media)
            fresh = engine.scan(proxy)
            self.assertTrue(any('clean_span' in s for s in fresh))
            proxy.with_suffix('.black-v1.json').unlink()
            sheet = proxy.with_suffix('.json')
            engine.save(sheet, [dict(start=4, end=116, motion=1)])
            old = sheet.read_bytes()
            upgraded = engine.scan(proxy)
            self.assertLess(upgraded[0]['clean_span'][1], 72)
            with patch.object(engine.subprocess, 'Popen', side_effect=AssertionError):
                self.assertEqual(engine.scan(proxy), upgraded)
            with patch.object(engine, 'boundaries', return_value=[0,48,96]):
                out = workflow.build(job, lambda _: None)
                clips = project_ir.TimelineSession.load(out/'mad_project.json').video_clips
                self.assertTrue(all(c['frame']+c['length'] <= 72 for c in clips))
                job['shots'] = {'1':'1-1'}
                out = workflow.build(job, lambda _: None)
                locked = project_ir.TimelineSession.load(out/'mad_project.json').video_clips
                self.assertEqual(locked[0]['frame'], 36)
                self.assertLessEqual(locked[1]['frame'] + locked[1]['length'], 72)
            self.assertEqual(sheet.read_bytes(), old)

    def test_quiet_tail_only_after_last_sound_in_either_channel(self):
        x = np.zeros((48001, 2), np.float32)
        self.assertIsNone(engine.quiet_tail(x))
        x[:12000] = (0.2, -0.2)
        self.assertEqual(engine.quiet_tail(x), 1)
        x[-1, 1] = 0.1
        self.assertIsNone(engine.quiet_tail(x))
        x[36000:] = 0
        x[35999] = 0.1
        self.assertIsNone(engine.quiet_tail(x))

    def test_silent_ending_holds_without_shortening_or_overriding_outro(self):
        from copy import deepcopy
        import json
        from director import DirectorTask
        import quality
        import shot_vision
        with material_directory() as temp:
            root = Path(temp)
            audio, video = root/'song.wav', root/'video.mp4'
            engine.media(['-f','lavfi','-i','sine=duration=4,apad=whole_dur=9',audio])
            engine.media(['-f','lavfi','-i','testsrc2=s=320x180:r=24:d=10',video])
            job = dict(audio=str(audio), output=str(root/'out'), assets=[assets.suggest(video)])
            out = workflow.build(job, lambda _: None)
            session = project_ir.TimelineSession.load(out/'mad_project.json')
            last = session.video_clips[-1]
            self.assertIn('定格', last['note'])
            library = json.loads(engine.read(out/'library.json'))['shots']
            task = DirectorTask(session, library)
            self.assertTrue(task.clips[last['id']]['protected'])
            self.assertNotIn(last['shot'], task.catalog)
            # The derived proxy is not reusable even if project asset roles are absent.
            legacy = deepcopy(session.project)
            legacy['metadata'].pop('assets')
            legacy_task = DirectorTask(project_ir.TimelineSession(legacy), library)
            self.assertTrue(legacy_task.clips[last['id']]['protected'])
            self.assertNotIn(last['shot'], legacy_task.catalog)
            with self.assertRaisesRegex(ValueError, '定格片尾'):
                quality.exclusion_plan(session.project, library, [last['shot']])
            with self.assertRaisesRegex(ValueError, '定格片尾'):
                shot_vision.merge_reviews({}, library, {last['shot']: {'skip': True}})
            self.assertLess(last['start'], round(4 * engine.FPS))
            self.assertEqual(last['start'] + last['length'], round(9 * engine.FPS))
            target = out/'review.mp4'
            render.render(session.project, target, rate=24)
            def frame(t):
                raw = engine.media(['-ss',str(t),'-i',target,'-vf','scale=160:90',
                                    '-frames:v',1,'-pix_fmt','rgb24','-f','rawvideo','-'])
                self.assertEqual(len(raw), 160*90*3)
                return np.frombuffer(raw, np.uint8).astype(float)
            self.assertLess(np.abs(frame(5) - frame(8.8)).mean(), 1)
            self.assertGreater(np.abs(frame(3) - frame(5)).mean(), 2)
            outro = root/'outro.jpg'
            engine.media(['-i',video,'-frames:v',1,outro])
            job['assets'].append(dict(assets.suggest(outro), role='outro'))
            out = workflow.build(job, lambda _: None)
            self.assertFalse((out/'ending.mp4').exists())
            session = project_ir.TimelineSession.load(out/'mad_project.json')
            self.assertEqual(session.video_clips[-1]['source'], 1)

    def test_cancel_during_silent_ending_keeps_proxies_but_not_partial_project(self):
        from unittest.mock import patch
        with material_directory() as temp:
            root = Path(temp)
            audio, video = root/'song.wav', root/'video.mp4'
            engine.media(['-f','lavfi','-i','sine=duration=4,apad=whole_dur=9',audio])
            engine.media(['-f','lavfi','-i','testsrc2=s=320x180:r=24:d=10',video])
            output = root/'out'
            job = dict(audio=str(audio), output=str(output), assets=[assets.suggest(video)])
            messages = []
            original = engine._transcode

            def interrupted(args, cancelled):
                dst = Path(args[-1])
                if dst.name == 'ending_1.jpg':
                    # Simulate cancellation after writing partial preview, with the real
                    # encoded ending video already present in the staging directory.
                    self.assertTrue((dst.parent/'ending.mp4').stat().st_size > 0)
                    dst.write_bytes(b'partial preview')
                    raise InterruptedError('已停止初剪')
                return original(args, cancelled)

            with patch.object(engine, '_transcode', side_effect=interrupted):
                with self.assertRaisesRegex(InterruptedError, '停止'):
                    workflow.build(job, messages.append)
            self.assertIn('正在检查静音片尾…', messages)
            self.assertNotIn(workflow.WRITING_PROJECT, messages)
            self.assertEqual({p.name for p in output.iterdir()}, {'media'})
            self.assertTrue(engine.proxy_path(video, output/'media').is_file())
            self.assertTrue((workflow.build(job, lambda _: None)/'mad_project.json').is_file())

    def test_portrait_keeps_top_and_bottom_and_rebuilds_empty_proxy(self):
        with material_directory() as temp:
            root = Path(temp)
            src = root / "portrait.mp4"
            engine.media(["-f","lavfi","-i","color=green:s=180x320:d=2,"
                          "drawbox=0:0:iw:40:red:t=fill,drawbox=0:280:iw:40:blue:t=fill",src])
            proxy = engine.proxy_path(src, root)
            proxy.touch()
            self.assertEqual(proxy, engine.prepare(src, root))
            frame = engine.media(["-i",proxy,"-vf","scale=192:108","-frames:v",1,
                                  "-f","rawvideo","-pix_fmt","rgb24","-"])
            rgb = np.frombuffer(frame, np.uint8).reshape(108,192,3)
            self.assertGreater(rgb[5,96,0], 220)
            self.assertGreater(rgb[-5,96,2], 220)
            self.assertLess(rgb[54,20].max(), 10)
            self.assertGreater(rgb[54,96,1], 100)

    def test_bad_input_keeps_assignments_and_blocks_stale_shot_ids(self):
        with material_directory() as temp:
            root = Path(temp)
            audio = root / "music.wav"
            engine.media(["-f","lavfi","-i","sine=duration=5",audio])
            bad = root / "broken.mp4"
            bad.write_bytes(b"broken")
            still = root / "opening.png"
            engine.media(["-f","lavfi","-i","color=red:s=320x240","-frames:v",1,still])
            end = root / "end.jpg"
            engine.media(["-f","lavfi","-i","color=blue:s=320x240","-frames:v",1,end])
            job = dict(audio=str(audio), output=str(root/"out"),
                       assets=[assets.suggest(p) for p in (bad, still, end)])
            messages = []
            out = workflow.build(job, messages.append)
            session = project_ir.TimelineSession.load(out/"mad_project.json")
            self.assertTrue(any("跳过" in m and bad.name in m for m in messages))
            self.assertEqual(session.project["metadata"]["skipped_assets"][0]["path"], str(bad))
            self.assertEqual(session.video_clips[0]["source"], 0)
            self.assertEqual(len(session.project["media"]["videos"]), 2)
            with self.assertRaisesRegex(ValueError, "编号错位"):
                workflow.build(dict(job, shots={"1":"2-1"}), messages.append)
            with self.assertRaisesRegex(ValueError, "broken.mp4"):
                workflow.build(dict(job, assets=job["assets"][:1]), messages.append)

    def test_read_only_estimate_skips_disabled_and_reuses_proxies(self):
        from unittest.mock import patch
        from atomic_files import retry_windows_lock
        tmp = TemporaryDirectory()
        self.addCleanup(retry_windows_lock, tmp.cleanup)
        with self.subTest("metadata only"):
            root = Path(tmp.name)
            audio, src, still = (root / name for name in ('song.wav', 'ep.mp4', 'img.png'))
            for f in (audio, src, still):
                f.write_bytes(b'fixture')
            out = root / 'work'
            config = dict(output=out, audio=audio, vision=dict(enabled=True, multi_frame=True),
                          assets=[dict(path=p, role='auto') for p in (src, still, src, root/'lost.mp4')]
                          + [dict(path=root/'hidden.mp4', role='skip')])
            with patch.object(workflow, '_probe_seconds', return_value=35) as probe:
                cold = workflow.estimate_job(config)
                self.assertEqual(probe.call_count, 2)
            self.assertFalse(out.exists())
            self.assertEqual(cold['unknown'], ['lost.mp4'])
            self.assertEqual(cold['frames'], 31)
            self.assertIn("空间不足", workflow.estimate_message(dict(cold, free=1)))
            cache = out/'media'
            cache.mkdir(parents=True)
            proxy = engine.proxy_path(src, cache)
            proxy.write_bytes(b'cached')
            proxy.with_suffix('.json').write_text('[{},{}]')
            engine.proxy_path(audio, cache, True).write_bytes(b'cached')
            with patch.object(workflow, '_probe_seconds') as probe:
                warm = workflow.estimate_job(config)
                probe.assert_not_called()
            self.assertEqual((warm['cached'], warm['scans'], warm['frames']), (1, 1, 7))
            self.assertLess(warm['bytes'], cold['bytes'])
            with self.assertRaises(InterruptedError):
                workflow.estimate_job(config, cancelled=lambda: True)

    def test_stop_proxy_and_resume_cached_sources(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / 'cache'
            cache.mkdir()
            src = root / 'a.png'
            engine.media(['-f','lavfi','-i','color=blue:s=320x200','-frames:v',1,src])
            done = engine.prepare(src, cache)
            before = done.stat().st_mtime_ns
            other = root / 'b.png'
            other.write_bytes(src.read_bytes())
            with self.assertRaises(InterruptedError):
                engine.prepare(other, cache, cancelled=lambda: any(cache.glob('tmp_*')))
            self.assertFalse(list(cache.glob('tmp_*')))
            self.assertEqual(engine.prepare(src, cache).stat().st_mtime_ns, before)
            self.assertTrue(engine.prepare(other, cache).is_file())

    def test_resume_partial_multiframe(self):
        from unittest.mock import Mock, patch
        import shot_samples
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / 'clip.mp4'
            video.write_bytes(b'fixture')
            entries = [('1-1', dict(start=0, end=40))]
            analyzer = Mock()
            analyzer.describe.side_effect = lambda image: {}
            def images(path, positions):
                for p in positions:
                    yield p, engine.Image.new('RGB', (320,180))
            with patch.object(shot_samples, 'source_images', images), patch('shot_vision.has_text', return_value=False):
                args = (video, entries, analyzer, root, lambda _: None)
                with self.assertRaises(InterruptedError):
                    shot_samples.analyze_samples(*args, cancelled=lambda: analyzer.describe.call_count >= 1)
                self.assertEqual(len(shot_samples.analyze_samples(*args)['1-1']), 3)
                self.assertEqual(analyzer.describe.call_count, 3)

    def test_folder(self):
        with material_directory() as temp:
            root=Path(temp)
            (root/'cg').mkdir()
            (root/'media').mkdir()
            for filename in ['10.mp4','2.mp4','cg/封面.png','media/d.mp4','media/.mad-cache',
                             'logo.png','unfinished.mkv.bc!']:
                (root/filename).write_bytes(b'test')
            (root/'empty.mov').touch()
            rows=assets.discover(root)['assets']
            self.assertEqual([Path(r['path']).name for r in rows],['2.mp4','10.mp4','封面.png','logo.png'])
            self.assertEqual([r['role'] for r in rows],['auto','auto','intro','skip'])

    def test_reservations(self):
        rows=[{'role':'intro'},{'role':'at','time':'0:02.5'},{'role':'outro'}]
        self.assertEqual(assets.assignments(rows,[0,20,40,60],10),{0:0,1:1,2:2})
        with self.assertRaises(ValueError):
            assets.assignments(rows+[{'role':'at','time':3}],[0,20,40,60],10)
        with self.assertRaises(ValueError):
            assets.seconds('01:60')

    def test_preview_layers_follow_handles_and_speed(self):
        videos = [dict(path="left", fps=24), dict(path="right", fps=48)]
        clips = [dict(start=0, length=48, shot="A", source=0, frame=10, speed=1., effect="cut"),
                 dict(start=48, length=48, shot="B", source=1, frame=1, speed=1.5, effect="dissolve",
                      transition_in=8)]
        shots = {"A": dict(source=0, start=0, end=66)}
        layers = list(render.preview_layers(clips, 1, 51, 24, videos, shots))
        self.assertEqual([layer[1] for layer in layers], [61, 10])
        self.assertAlmostEqual(layers[-1][-1], 4/9)
        self.assertEqual(len(list(render.preview_layers(clips, 1, 56, 24, videos, shots))), 1)
        positions = [next(render.preview_layers(clips, 1, f, 24, videos, {}))[1] for f in range(48, 56)]
        self.assertLess(max(positions), 58)
        self.assertGreater(len(set(positions)), 4)

    def test_moving_dissolve_keeps_duration_and_source_bounds(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            p = project_ir.new_empty_project()
            p['fps'] = dict(num=24, den=1)
            clips = []
            videos = []
            for idx in range(2):
                # Two ramps in separate halves. White/black reference bars allow
                # measuring each source independently of the transition alpha.
                expr = ("if(lt(X,W/4),200,if(lt(X,W/2),40+5*N,16))" if not idx
                        else "if(lt(X,W/2),16,if(lt(X,3*W/4),40+5*N,200))")
                path = root / f"{idx}.mkv"
                engine.media(["-f", "lavfi", "-i", "color=black:s=160x90:r=24:d=1",
                              "-vf", f"geq=lum='{expr}':cb=128:cr=128", "-c:v", "ffv1", path])
                videos.append(dict(path=str(path), fps=24))
                clips.append(dict(id=str(idx), shot=str(idx), start=idx*24, length=24, source=idx,
                                  frame=0, speed=1., opacity=1., scale=100., effect="dissolve" if idx else "cut"))
            p["media"]["videos"] = videos
            p["tracks"]["video"] = [dict(clips=clips)]
            self.assertEqual(render.safe_tail(clips[0], dict(source=0, start=0, end=27), 24,24,24,7), 3)
            self.assertEqual(render.safe_tail(clips[0], dict(source=1, start=0, end=50), 24,24,24,7), 0)
            clips[0]["transition_out"] = 8
            out = root / "moving.mp4"
            render.render(p, out, rate=24)
            pixels = engine.media(["-i", out, "-vf", "scale=80:44", "-pix_fmt", "gray", "-f", "rawvideo", "-"])
            frames = np.frombuffer(pixels, np.uint8).reshape(-1,44,80)
            self.assertEqual(len(frames), 48)
            bars = frames[24:32,20,[10,30,50,70]].astype(float)
            self.assertTrue(np.all(np.diff(bars[:,0]) < 0))
            self.assertTrue(np.all(np.diff(bars[:,3]) > 0))
            for ramp in (bars[:,1]/bars[:,0], bars[:,2]/bars[:,3]):
                self.assertGreater(ramp[-2] - ramp[1], .04)

    def test_still_only_and_encoder(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            engine.media(['-f','lavfi','-i','color=blue:s=320x200','-frames:v','1',root/'cg.png'])
            engine.media(['-f','lavfi','-i','sine=duration=3.5',root/'song.wav'])
            plan=assets.discover(root)
            plan.update(audio=str(root/'song.wav'),output=str(root/'output'),instructions='测试')
            out=workflow.build(plan,lambda _:None)
            project=project_ir.TimelineSession.load(out/'mad_project.json').project
            self.assertEqual(project['metadata']['instructions'],'测试')
            self.assertTrue(Path(project['metadata']['library_json']).is_file())
            target=root/'clip.mp4'
            with self.assertRaises(InterruptedError):
                render.render(project,target,cancelled=lambda:True)
            self.assertFalse(target.exists())
            render.render(project,target,rate=24)
            self.assertEqual(count_frames_and_secs(str(target))[0],84)
            with self.assertRaises(ValueError):
                render.render(project,target)


if __name__=='__main__':
    unittest.main()

