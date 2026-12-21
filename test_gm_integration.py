"""Smoke test Qt connections using only synthetic files and a temporary manifest."""
import os,sys,time,json,unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock,patch
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,str(Path(__file__).resolve().parent))
from qt_ui.pages import ws
from qt_ui.karaoke_studio import Studio
from qt_ui import workflow_tools as tools
from PySide6 import QtWidgets as W
import engine
import karaoke

app=W.QApplication.instance() or W.QApplication([])

class IntegrationGM(unittest.TestCase):
    def run_report(self,dialog):
        limit=time.monotonic()+45
        while dialog.busy and time.monotonic()<limit:
            app.processEvents()
            time.sleep(.01)
        self.assertIsNotNone(dialog.result_data,dialog.summary.toPlainText())
        self.assertTrue(dialog.summary.toPlainText())
        self.latest=dialog.result_data
        return 1

    def test_connections(self):
        with TemporaryDirectory() as tmp,patch.object(tools.Report,'exec',lambda d:self.run_report(d)):
            root=Path(tmp)
            ctx=ws.ProjectContext()
            ctx.project_dir=root
            ctx.project_file=root/'demo.json'
            path=root/'demo.lrc'
            path.write_text('[00:00.50]風[00:01.50]空[00:02.50]',encoding='utf8')
            ctx.update(timed_lrc=str(path),lyrics_file=str(path),export_dir=tmp)
            studio=Studio(ctx,Mock())
            preset=root/'style.json'
            studio.size.setValue(73)
            with patch.object(tools,'new_file',return_value=str(preset)):
                tools.subtitle_action(studio,'save')
            self.assertTrue(preset.exists(),studio.status.text())
            studio.size.setValue(89)
            with patch.object(tools,'choose',return_value=str(preset)),patch.object(W.QMessageBox,'question',return_value=W.QMessageBox.StandardButton.Yes):
                tools.subtitle_action(studio,'load')
            self.assertEqual(studio.size.value(),73,studio.status.text())
            jsx=root/'sample.jsx'
            with patch.object(tools,'new_file',return_value=str(jsx)),patch.object(W.QInputDialog,'getItem',return_value=('60',True)):
                tools.subtitle_action(studio,'ae')
            self.assertTrue(jsx.exists(),studio.status.text())
            ass=root/'demo.ass'
            karaoke.write_ass(path,ass)
            with patch.object(tools,'choose',return_value=str(ass)),patch.object(W.QInputDialog,'getInt',return_value=(1,True)):
                tools.subtitle_action(studio,'pixels')
            self.assertEqual(self.latest['checked_count'],1,studio.status.text())
            lex=root/'test.json'
            lex.write_text(json.dumps([dict(surface='風',kana='かぜ')]),encoding='utf8')
            studio.edit=W.QPlainTextEdit('風')
            with patch.object(tools,'choose',return_value=str(lex)):
                tools.lexicon(studio)
            self.assertEqual(self.latest['summary']['total_matches'],1)
            audio=root/'audio.wav'
            engine.media(['-f','lavfi','-i','sine=duration=3',audio])
            studio.f_ref=studio.f_tgt=Mock()
            studio.f_ref.path.return_value=str(audio)
            tools.audio(studio)
            self.assertIn('classification',self.latest)
            runner=tools.Runner(studio)
            runner.launch('plan')
            self.assertEqual(self.latest['mode'],'plan')
            with patch.object(W.QFileDialog,'getExistingDirectory',return_value=tmp):
                runner.launch('run')
            self.assertNotEqual(self.latest['overall_status'],'failed',self.latest['steps'])
            state=self.latest['state_file']
            self.assertTrue(Path(state).exists())
            with patch.object(tools,'choose',return_value=state):
                runner.launch('resume')
            self.assertEqual(self.latest['mode'],'resume')
            import song_runner
            ctx.set_extra('singer_roles',dict(assignments={'1':'lead'},signature='stale'))
            with self.assertRaisesRegex(ValueError,'声部分配'):
                song_runner.plan_song(ctx.to_dict(),base_dir=root)
            tools.environment(studio)
            self.assertIn('core_ready',self.latest['summary'])

