"""Offline MAD selection, source audit and review round trips."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
import sys
import json
import unittest
import numpy as np
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parent/'mad'))
import engine
import project_ir as ir
import quality
import shot_vision as vision
import workflow


class VisionTests(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.src=self.root/'source.mp4'
        self.src.touch()
        self.lib={'1-1':dict(source=0,start=0,end=100,motion=1,vision=dict(target=False,tags=['雨']))}
        cuts=[dict(start=0,length=48,source=0,frame=4,shot='1-1')]
        self.project=ir.from_legacy_timeline(dict(duration=2,sources=[dict(path=str(self.src))],cuts=cuts))
        self.project['metadata']['assets']=[dict(path=str(self.src),role='auto')]

    def test_screen_motion_and_framing(self):
        from shot_samples import horizontal_motion, motion_profile
        rng = np.random.default_rng(10)
        base = rng.integers(0, 256, size=(4,64), dtype=np.uint8)
        def direction(pixels, offsets):
            return horizontal_motion([dict(motion_profile=motion_profile(
                Image.fromarray(np.roll(pixels, dx, axis=1)))) for dx in offsets])
        self.assertEqual(direction(base, [0, 2, 5]), 1)
        self.assertEqual(direction(base, [0, -3, -6]), -1)
        self.assertEqual(direction(base, [0, 3, 0]), 0)
        self.assertEqual(direction(base, [0, 0, 0]), 0)
        self.assertEqual(direction(np.zeros_like(base), [0, 2, 4]), 0)
        self.assertEqual(direction(np.tile(base[:, :4], (1,16)), [0, 2, 4]), 0)
        self.assertEqual(horizontal_motion([{}, {}, {}]), 0)
        left = dict(motion_x=-1, faces=1, face_height=.24)
        right = dict(motion_x=1, faces=1, face_height=.24)
        self.assertLess(workflow.continuity_cost(left, [left]), workflow.continuity_cost(right, [left]))
        self.assertEqual(workflow.continuity_cost(left, [left], True),
                         workflow.continuity_cost(right, [left], True))
        self.assertLess(workflow.continuity_cost(dict(left, face_height=.1), [left, left]),
                        workflow.continuity_cost(left, [left, left]))
        self.assertEqual(workflow.framing({}), "")

    def test_texture_consensus_rejects_vertical_partial_zoom_and_cuts(self):
        from shot_samples import motion_grid,motion_measure
        rng=np.random.default_rng(2026)
        base=rng.integers(25,211,size=(36,64),dtype=np.uint8)
        def encode(p):return {'motion_grid':motion_grid(Image.fromarray(np.uint8(p)))}
        def test(arrays):return motion_measure([encode(x) for x in arrays]).get('motion_x',0)
        self.assertEqual(test([np.roll(base,i*3,axis=1) for i in range(3)]),1)
        self.assertEqual(test([np.roll(base,-i*3,axis=1) for i in range(3)]),-1)
        self.assertEqual(test([np.roll(base,i*3,axis=0) for i in range(3)]),0)
        self.assertEqual(test([np.roll(base,x,axis=1) for x in (0,3,0)]),0)
        self.assertEqual(test([base,base+12,base+23]),0)
        self.assertEqual(test([np.roll(base,3*i,axis=1)+12*i for i in range(3)]),1)
        local=[base.copy() for i in range(3)]
        for i,p in enumerate(local):
            p[5:15,22:45]=np.roll(base[5:15,22:45],3*i,axis=1)
        self.assertEqual(test(local),0)
        zoom=[]
        for i in (0,2,4):
            pic=Image.fromarray(base).resize((64+2*i,36+2*i))
            zoom.append(np.asarray(pic.crop((i,i,i+64,i+36))))
        self.assertEqual(test(zoom),0)
        self.assertEqual(test(rng.integers(0,255,size=(3,36,64),dtype=np.uint8)),0)

    def test_motion_only_cache_and_disabled_preference(self):
        from shot_samples import annotate_motion_only
        source=Path(self.src)
        data=np.random.default_rng(91).integers(0,255,size=(36,64),dtype=np.uint8)
        def frames(path,requested):
            for i,frame in enumerate(sorted(requested)):
                yield frame,Image.fromarray(np.roll(data,3*i,axis=1))
        lib={'1-1':dict(start=0,end=100,source=0)}
        cfg=[dict(path=str(source))]
        with patch('shot_samples.source_images',side_effect=frames) as decode:
            annotate_motion_only(cfg,lib,self.root,lambda _:None)
            annotate_motion_only(cfg,lib,self.root,lambda _:None)
        self.assertEqual(decode.call_count,1)
        info=lib['1-1']['vision']
        self.assertEqual(info['motion_x'],1)
        self.assertGreaterEqual(info['motion_confidence'],.5)
        self.assertLess(workflow.continuity_cost(info,[info]),
                        workflow.continuity_cost(dict(info,motion_x=-1),[info]))
        self.assertEqual(workflow.continuity_cost(info,[info],use_motion=False),0)
        self.assertFalse(workflow.motion_pacing({}))
        self.assertTrue(workflow.motion_pacing(dict(vision=dict(multi_frame=True))))
        self.assertFalse(workflow.motion_pacing(dict(vision=dict(multi_frame=True),motion_continuity=False)))
        with patch('shot_samples.source_images',side_effect=OSError('locked')):
            notes=[]
            source.write_bytes(b'updated')
            annotate_motion_only(cfg,lib,self.root,notes.append)
            self.assertIn('按原规则继续', notes[-1])

    def test_report_counts_direction_and_uncertainty_per_section(self):
        import copy
        tr=self.project['tracks']['video'][0]['clips']
        sample=tr[0]
        self.project['metadata']['music_sections']=[dict(frame=0),dict(frame=96)]
        lib={}
        for i,direction in enumerate((1,1,-1,1,-1,0)):
            key=f'1-{i+1}'
            lib[key]=dict(start=0,end=100,source=0,vision={'motion_x':direction,'motion_confidence':.8})
            clip=copy.deepcopy(sample)
            clip.update(id=f'c{i+1:03d}',shot=key,start=i*48)
            if i:tr.append(clip)
            else:tr[0]=clip
        report=quality.inspect(self.project,lib)
        self.assertEqual(report['motion_continuity'],
                         dict(comparable=3,same=1,opposite=2,unknown=1,section_breaks=1))
        self.assertEqual(report['errors'],0)
        self.assertFalse(vision.review_plan(self.project)['motion_continuity'])
        self.project['metadata']['cut_settings']={'motion_continuity':True}
        self.assertTrue(vision.review_plan(self.project)['motion_continuity'])

    def test_section_pacing_and_legacy_plans(self):
        flux = np.repeat([.2, 2., .2], 2000)
        sections = engine.music_sections(60, .5, 0, flux)
        self.assertEqual([s["kind"] for s in sections], ["calm", "drive", "calm"])
        points = engine.boundaries(60, .5, 0, flux, [], sections)
        self.assertTrue(all(s["frame"] in points for s in sections))
        self.assertEqual(points[-1], round(60 * engine.FPS))
        self.assertGreaterEqual(min(np.diff(points)), 23)
        starts = [points.index(s["frame"]) for s in sections]
        self.assertGreater(starts[2]-starts[1], starts[1])
        self.assertFalse(engine.music_sections(60, .5, 0, np.ones(6000)))
        self.assertFalse(workflow.section_pacing({"shots": {"1": "1-1"}}))
        self.assertFalse(workflow.section_pacing({"vision": {"cues": {"1": ["雨"]}}}))
        self.assertFalse(vision.review_plan(self.project)["section_pacing"])
        self.project["metadata"]["cut_settings"] = {"section_pacing": True}
        self.assertTrue(vision.review_plan(self.project)["section_pacing"])

    def test_pushes_follow_motifs_and_avoid_fast_motion(self):
        cuts = [dict(shot=str(i), start=i*48, length=48, source=0, note="",
                     effect="cut", wanted=["夜景"] if i == 2 else []) for i in range(10)]
        shots = {c["shot"]: dict(motion=.2, vision={"tags": ["夜景"]}) for c in cuts}
        shots["7"]["motion"] = 8.
        flux = np.ones(2100)
        flux[1400:1600] = 5
        workflow.plan_pushes(cuts, shots, [{"kind": "video"}], flux, .5)
        selected = [i for i, c in enumerate(cuts) if c["effect"] == "push"]
        self.assertIn(2, selected)
        self.assertNotIn(7, selected)
        self.assertTrue(all(b - a >= 4 for a, b in zip(selected, selected[1:])))
        self.assertIn("歌词意象", cuts[2]["note"])

    def test_lyrics(self):
        path=self.root/'song.lrc'
        path.write_text('[offset:+120]\n[00:02.30]木陰<00:03.00>の蝶\n[00:05]星空',encoding='utf8')
        self.assertEqual(engine.lyrics(path),[[2.18,'木陰の蝶'],[4.88,'星空']])
        self.assertEqual(set(vision.cues('木陰の蝶')),{'树荫','蝴蝶'})
        self.assertFalse(vision.cues('lalala'))

    def test_rank(self):
        info={'tags':['夜景'],'hash':'1234'}
        self.assertLess(vision.priority(info,['夜景'],[]),vision.priority(info,[],[]))
        self.assertGreater(vision.priority(info,['夜景'],['1235']),0)
        self.assertLess(vision.priority({'target':True},[],[]),0)
        self.assertGreater(vision.priority({'target':False,'faces':1},[],[]),0)
        self.assertFalse(vision.similar(None,'1234'))

    def test_edge_detection(self):
        frames=np.full((18,90,160,3),110,dtype=np.uint8)
        self.assertFalse(quality.edge_flags(frames))
        frames[-1,:22,:40]=255
        self.assertIn('corner',{f[0] for f in quality.edge_flags(frames)})
        frames[-1]=0
        self.assertEqual({'blank','edge_cut'},{f[0] for f in quality.edge_flags(frames)})
        self.assertEqual(quality.edge_flags(frames*0)[0][0],'blank')

    def test_quality_and_cancel(self):
        clips=self.project['tracks']['video'][0]['clips']
        clips.append({**clips[0],'id':'c002','start':52,'transition_in':30,'speed':3})
        report=quality.inspect(self.project,self.lib)
        self.assertEqual({i['code'] for i in report['issues']},{'gap','bounds','transition','reuse'})
        self.assertEqual(report['errors'],2)
        with self.assertRaises(InterruptedError):
            quality.inspect(self.project,self.lib,cancelled=lambda:True)

    def test_issue_frames(self):
        frames=np.full((48,90,160,3),110,dtype=np.uint8)
        frames[-1]=0
        previews={}
        with patch.object(quality.subprocess,'run',return_value=Mock(stdout=frames.tobytes())), \
                patch.object(quality.models,'ready',return_value=False):
            report=quality.inspect(self.project,self.lib,True,previews=previews)
        self.assertEqual(report['checked_sources'],1)
        self.assertEqual(report['issues'][0]['source_frame'],51)
        self.assertEqual(report['issues'][0]['frame'],47)
        path=self.root/'flag.png'
        self.assertEqual(quality.issue_sheet(self.project,report,previews,path),2)
        with self.assertRaises(FileExistsError):
            quality.issue_sheet(self.project,report,previews,path)

    def test_override_undo_save_and_reset(self):
        (self.root/'library.json').write_text(json.dumps(dict(shots=self.lib)),encoding='utf8')
        session=ir.TimelineSession(self.project,path=self.root/'mad_project.json')
        marked=session.review_shots(self.lib,{'1-1':dict(target=True,tags=['蝴蝶'])})
        self.assertTrue(session.dirty)
        self.assertFalse(self.lib['1-1']['vision']['target'])
        self.assertTrue(marked['1-1']['vision']['target'])
        self.assertTrue(session.undo())
        self.assertFalse(ir.load_shot_library(session.project,session.path)['1-1']['vision']['target'])
        self.assertTrue(session.redo())
        loaded=ir.TimelineSession.load(session.save())
        library=ir.load_shot_library(loaded.project,loaded.path)
        self.assertTrue(library['1-1']['vision']['target'])
        restored=loaded.review_shots(library,{'1-1':None})
        self.assertEqual(restored['1-1']['vision'],self.lib['1-1']['vision'])
        self.assertEqual(vision.review_plan(loaded.project)['vision']['bound_sources'],[str(self.src)])
        for bad in ({'2-1':None},{'1-1':{'tags':'蝴蝶'}},{'1-1':{'target':'no'}}):
            with self.assertRaises(ValueError):
                loaded.review_shots(library,bad)

    def test_skip_plan_respects_locks(self):
        plan=quality.exclusion_plan(self.project,self.lib,['1-1'])
        self.assertTrue(plan['vision']['shots']['1-1']['skip'])
        self.assertNotIn('vision',self.project['metadata'])
        self.project['metadata']['cut_settings']={'shots':{'1':'1-1'}}
        with self.assertRaises(ValueError):
            quality.exclusion_plan(self.project,self.lib,['1-1'])

    def test_reference_margin_and_cache(self):
        options=dict(enabled=True,references=['target'],avoid_references=['other'])
        sources=[{'path':str(self.src)}]
        with patch.object(vision,'Analyzer') as cls,patch.object(vision,'has_text',return_value=False):
            fake=cls.return_value
            fake.references.side_effect=lambda paths:np.array([[1.,0.]]) if paths==['target'] else np.array([[.995,.1]])
            fake.describe.return_value=dict(embeddings=[[1.,0.]],tags=['人物'],faces=1,scene_scores={'人物':.33})
            Image.new('RGB',(128,88),'grey').save(self.root/'source_1.jpg')
            for margin,expected in [(.008,False),(.002,True)]:
                options['margin']=margin
                vision.annotate(sources,self.lib,dict(vision=options),self.root,lambda _:None)
                self.assertIs(self.lib['1-1']['vision']['target'],expected)
            self.assertEqual(fake.describe.call_count,1)

    def test_keyword_events_across_timed_characters(self):
        path=self.root/'song.lrc'
        path.write_text('[offset:+250]\n[00:00:50]●[00:01:25]木<00:01.60>陰[00:04.25]の[00:04.50]蝶\n[00:06.50]夜',encoding='utf8')
        events=vision.timed_cues(engine.lyric_lines(path),[0,20,40,60,80],10)
        self.assertEqual(list(events),[0,2,3])
        self.assertEqual(events[0][0],dict(tag='树荫',seconds=1.,word='木陰',precision='word'))
        self.assertEqual(events[2][0]['seconds'],4.25)
        self.assertEqual(events[3][0]['precision'],'line')
        self.assertEqual(vision.cues('夢見鳥'),['蝴蝶'])

    def test_source_sampler_exact_across_batches(self):
        import shot_samples
        path=self.root/'test.mp4'
        engine.media(['-f','lavfi','-i','testsrc2=size=320x180:rate=24000/1001','-frames:v','140',
                      '-c:v','libx264','-preset','ultrafast',path])
        raw=engine.media(['-i',path,'-vf','scale=320:180:flags=area','-fps_mode','passthrough',
                          '-pix_fmt','rgb24','-f','rawvideo','-'])
        frames=np.frombuffer(raw,np.uint8).reshape((-1,180,320,3))
        nums=list(range(7,80))+[91,119,122]
        found=list(shot_samples.source_images(path,nums))
        self.assertEqual([n for n,_ in found],nums)
        for n,image in found:
            self.assertTrue(np.array_equal(frames[n],np.asarray(image)),n)

    def test_votes_and_override(self):
        yes=dict(tags=['夜景'],scene_scores={'夜景':.31,'睡眠':.23},embeddings=[[1.,0.]],
                 faces=1,blank=False,text=False,hash='01')
        no=dict(yes,tags=['海边'],scene_scores={'海边':.29,'室内':.25},embeddings=[[0.,1.]],text=True)
        group=[dict(yes,frame=5),dict(no,frame=10),dict(yes,frame=15)]
        info=vision.summarize_samples(group,np.array([[1.,0.]]),[],.88,.01,'角色')
        self.assertEqual(info['target_votes'],2)
        self.assertTrue(info['target'])
        self.assertIn('夜景',info['tags'])
        self.assertIn('疑似文字',info['tags'])
        self.assertNotIn('embeddings',info)
        self.assertNotIn('夜景',vision.apply_manual(info,dict(tags=['树荫']))['tags'])
        group[0]=dict(no,frame=5)
        info=vision.summarize_samples(group,np.array([[1.,0.]]),[],.88,.01,'角色')
        self.assertFalse(info['target'])
        self.assertIn('主角待确认',info['tags'])

    def test_samples_cached_before_manual(self):
        import shot_samples
        record=dict(tags=['海边'],scene_scores={'海边':.29,'室内':.25},embeddings=[],faces=0,hash='01')
        group=[(n,Image.new('RGB',(320,180),'grey')) for n in shot_samples.sample_positions(self.lib['1-1'])]
        config=dict(vision=dict(enabled=True,multi_frame=True,shots={'1-1':dict(tags=['夜景'])}))
        with patch.object(vision,'Analyzer') as cls,patch.object(vision,'has_text',return_value=False), \
                patch.object(shot_samples,'source_images',return_value=group) as decode:
            cls.return_value.references.return_value=[]
            cls.return_value.describe.return_value=record
            vision.annotate([{'path':self.src}],self.lib,config,self.root,lambda _:None)
            self.assertEqual(self.lib['1-1']['vision']['tags'],['夜景'])
            fresh={'1-1':dict(source=0,start=0,end=100)}
            config['vision']['shots']={}
            vision.annotate([{'path':self.src}],fresh,config,self.root,lambda _:None)
            self.assertEqual(fresh['1-1']['vision']['tags'],['海边'])
            self.assertEqual(decode.call_count,1)

    def test_similar_compositions_across_song(self):
        from shot_samples import CompositionIndex,appearance
        a=appearance(Image.new('RGB',(32,18),'red'))
        b=appearance(Image.new('RGB',(32,18),'blue'))
        self.lib['1-1']['vision'].update(appearance=a,hash='ffab')
        self.lib['1-2']=dict(self.lib['1-1'],vision=dict(appearance=a,hash='ffac'))
        self.lib['1-3']=dict(self.lib['1-1'],vision=dict(appearance=b,hash='ffac'))
        index=CompositionIndex(self.lib)
        index.remember('1-1')
        self.assertEqual(index.previous,{'1-2':'1-1'})
        clips=self.project['tracks']['video'][0]['clips']
        for n in range(1,9):
            clips.append(dict(clips[0],id=f't{n}',shot='1-2' if n==8 else f'2-{n}',start=n*48))
        self.assertEqual([i['code'] for i in quality.inspect(self.project,self.lib)['issues']],['composition'])

    def test_cue_sheet_rechecks_timeline(self):
        self.project['metadata']['lyric_events']=[dict(tag='雨',word='雨',seconds=.2,precision='word')]
        report=quality.inspect(self.project,self.lib)
        self.assertEqual(report['cue_matches'],1)
        img=Image.new('RGB',(336,189),'green')
        path=self.root/'cues.png'
        with patch.object(engine,'media',return_value=img.tobytes()):
            self.assertEqual(quality.cue_sheet(self.project,report,path),1)
            with self.assertRaises(FileExistsError):
                quality.cue_sheet(self.project,report,path)
            with self.assertRaises(InterruptedError):
                quality.cue_sheet(self.project,report,path,cancelled=lambda:True)
        self.lib['1-1']['vision']['tags']=[]
        self.assertEqual(quality.inspect(self.project,self.lib)['issues'][0]['code'],'lyric_cue')

    def test_keep_scarce_motif_for_later_lyric(self):
        shots=[dict(start=100*i,end=100*i+80,motion=2) for i in range(4)]
        engine.save(self.src.with_suffix('.json'),shots)
        engine.save(self.src.with_suffix('.black-v1.json'), [])
        Image.new('RGB',(512,88),'grey').save(self.src.with_name('source_1.jpg'))
        options={'shots':{'1-1':{'tags':['雨']},'1-2':{'tags':['雨','蝴蝶']}}}
        cfg=dict(videos=[str(self.src)],audio=str(self.src),output=str(self.root/'out'),vision=options)
        with patch.object(engine,'prepare',side_effect=lambda path,*_:Path(path)), \
                patch.object(engine,'lyric_lines',return_value=[(2.1,'雨',[2.1]),(4.1,'蝴蝶',[4.1,4.2])]), \
                patch.object(engine,'timing',return_value=(6,.5,0,np.ones(610),None)), \
                patch.object(engine,'boundaries',return_value=[0,48,96,144]):
            def sequence():
                job=workflow.build(cfg,lambda _:None)
                return [c['shot'] for c in json.loads((job/'timeline.json').read_bytes())['cuts']]
            self.assertEqual(sequence(),['1-3','1-1','1-2'])
            cfg['shots']={'1':'1-2'}
            self.assertEqual(sequence()[0],'1-2')
            cfg['shots']={'3':'1-1'}
            options['cues']={'3':[]}
            self.assertEqual(sequence(),['1-3','1-2','1-1'])

    def test_motion_fit_and_reserved_candidates(self):
        for kind, preferred, other in [('calm',1,4),('drive',4,1)]:
            self.assertLess(workflow.motion_fit(1,preferred,dict(kind=kind)),
                            workflow.motion_fit(1,other,dict(kind=kind)))
        self.assertLess(workflow.motion_fit(2,4,None), workflow.motion_fit(2,1,None))
        events={1:[{'tag':'雨'}]}
        def hold(strict=False, assigned=None):
            return workflow.reserve_motifs(events,[0,48,96],self.lib,set(self.lib),assigned or {},{},strict)
        self.assertEqual(hold(),{'1-1':1})
        self.assertEqual(hold(True),{})
        self.assertEqual(hold(assigned={1:0}),{})
        self.lib['1-1']['end']=47
        self.assertEqual(hold(),{})

    def test_manual_autocut_without_models(self):
        rows=[]
        for i in range(4):
            src=self.root/f'{i}.mp4'
            src.touch()
            engine.save(src.with_suffix('.json'),[dict(start=0,end=80,motion=1)])
            Image.new('RGB',(128,88),'grey').save(src.with_name(src.stem+'_1.jpg'))
            rows.append(dict(path=str(src),role='auto'))
        manual={'1-1':{'target':True},'2-1':{'tags':['蝴蝶']},'3-1':{'skip':True}}
        opts={'shots':manual,'cues':{'1':['蝴蝶']}}
        cfg=dict(assets=rows,audio=str(self.src),output=str(self.root/'out'),vision=opts)
        with patch.object(engine,'prepare',side_effect=lambda path,*_:Path(path)), \
                patch.object(engine,'scan',return_value=[dict(start=0,end=80,motion=1)]), \
                patch.object(engine,'timing',return_value=(6,.5,0,np.ones(610),None)), \
                patch.object(engine,'boundaries',return_value=[0,48,96,144]), \
                patch.object(vision,'Analyzer',side_effect=AssertionError):
            job=workflow.build(cfg,lambda _:None)
            cuts=json.loads((job/'timeline.json').read_bytes())['cuts']
            self.assertEqual([x['shot'] for x in cuts],['2-1','1-1','4-1'])
            self.assertIn('蝴蝶',cuts[0]['note'])
            opts['strict']=True
            with self.assertRaisesRegex(ValueError,'上一镜'):
                workflow.build(cfg,lambda _:None)
            opts['bound_sources']=['mismatch']
            with self.assertRaisesRegex(ValueError,'顺序'):
                workflow.build(cfg,lambda _:None)


if __name__=='__main__':
    unittest.main()
