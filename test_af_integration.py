import sys,os,json,time
from pathlib import Path
from unittest.mock import patch,Mock
from tempfile import TemporaryDirectory
import unittest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,str(Path(__file__).resolve().parent))
from qt_ui.pages import ProjectPage,ws,QtMadEditorWidget,SyllableRibbonWorkbench
from qt_ui.mad_materials import MaterialDialog
from qt_ui.karaoke_studio import Studio

from qt_ui.cue_review import CueReviewDialog
from qt_ui.singer_roles import SingerRolesDialog
from qt_ui.timing_review import TimingReviewDialog
from qt_ui.reference_gallery import ReferenceGalleryDialog
from qt_ui.project_health import ProjectHealthDialog
from qt_ui.mad_quality import TransitionDialog
from PySide6 import QtWidgets as W
import engine,project_ir as ir
app=W.QApplication.instance() or W.QApplication([])

def wait(cond):
    end=time.time()+15
    while time.time()<end:
        app.processEvents()
        if cond():return
        time.sleep(.01)
    raise AssertionError('timeout')
def done(d):
    d.accept()
    return d.result()

class Integration(unittest.TestCase):
    def test_workstation(self):
        with TemporaryDirectory() as t:
            root=Path(t)
            ctx=ws.ProjectContext()
            ctx.project_dir=root
            ctx.project_file=root/'check.json'
            shell=Mock()
            path=root/'demo.lrc'
            path.write_text('[00:01.00]空[00:02.00]\n[00:03.00]蝶[00:04.00]',encoding='utf8')
            ctx.update(timed_lrc=str(path),lyrics_file=str(root/'lost.lrc'),export_dir=t)
            studio=Studio(ctx,shell)
            def roles(d):
                rid=d.build_settings()['roles'][0]['id']
                d.assign_lines([2],rid)
                return done(d)
            with patch.object(SingerRolesDialog,'exec',roles):
                studio.edit_roles()
            dest=root/'demo.ass'
            with patch.object(W.QFileDialog,'getSaveFileName',return_value=(str(dest),'')):
                studio.save(False)
            assert dest.exists() and ',Singer1,,' in dest.read_text(encoding='utf8'),(studio.status.text(),shell.mock_calls)
            assert json.loads(ctx.project_file.read_bytes())['extras']['singer_roles']['assignments']

            with patch.object(SingerRolesDialog,'exec',lambda d:0):
                studio.edit_roles()
            self.assertTrue(studio.roles_for(str(path))['assignments'])
            original=path.read_bytes()
            path.write_bytes(b'\n'+original)
            with self.assertRaises(ValueError):
                studio.roles_for(str(path))
            path.write_bytes(original)
            page=ProjectPage(ctx,shell)
            def health(d):
                self.assertTrue(d.wait_for_scan())
                assert d.stage_relink('lyrics_file',str(path))[0]
                return done(d)
            with patch.object(ProjectHealthDialog,'exec',health):
                page.project_health()
            assert Path(ctx.lyrics_file)==path

            timed=SyllableRibbonWorkbench(ctx,shell)
            timed.load_lyrics(path,True)
            timed.doc.lines[1].tokens[0].end=None
            def timing(d):
                d.select_row(next(i for i,x in enumerate(d.visible_issues()) if x['line']==1))
                return done(d)
            with patch.object(TimingReviewDialog,'exec',timing):
                timed.review_timing()
            assert timed.current_line_idx==1
            timed.cleanup()

            from PIL import Image
            ref=root/'sample.png'
            Image.new('RGB',(40,40),'blue').save(ref)
            mat=MaterialDialog(dict(assets=[dict(path=str(ref),role='auto')],vision=dict(references=[str(ref)])))
            def gallery(d):
                d.clear_all()
                return done(d)
            with patch.object(ReferenceGalleryDialog,'exec',gallery):
                mat.gallery()
            assert not mat.refs and not mat.avoid

            ed=QtMadEditorWidget(shell=shell)
            try:
                vid=root/'test.mp4'
                engine.media(['-f','lavfi','-i','color=blue:size=320x180:rate=60:duration=2','-c:v','libx264',vid])
                cuts=[dict(start=i*24,length=24,shot=f'1-{i+1}',frame=0,source=0) for i in range(2)]
                p=ir.from_legacy_timeline(dict(duration=2,sources=[dict(path=str(vid))],cuts=cuts))
                p['metadata']['lyric_events']=[dict(tag='蝴蝶',seconds=.2,word='蝶',precision='word')]
                lib={k:dict(start=0,end=45,source=0,motion=0,vision=dict(tags=['蝴蝶'])) for k in ('1-1','1-2','1-108')}
                engine.save(root/'library.json',dict(shots=lib))
                ir.TimelineSession(p).save(root/'mad_project.json')
                ed.open_project_file(root/'mad_project.json',silent=True)
                before=ed.session.video_clips[0]['shot']
                def cue(d):
                    d.select_event(0)
                    assert d.stage_replacement('c001','1-108')
                    return done(d)
                with patch.object(CueReviewDialog,'exec',cue):
                    ed.review_cues()
                assert ed.session.video_clips[0]['shot']=='1-108',shell.mock_calls[-2:]
                ed.undo()
                assert ed.session.video_clips[0]['shot']==before

                with self.assertRaises(KeyError):
                    ed.session.replace_cue_shots(lib,{'c001':'1-108','c002':'missing'})
                self.assertEqual(ed.session.video_clips[0]['shot'],before)
                d=TransitionDialog(ed,str(vid))
                d.start()
                wait(lambda:not d.running)
                assert d.report and d.report['checked_boundaries']==1,d.status.text()

            finally:
                ed.cleanup()

