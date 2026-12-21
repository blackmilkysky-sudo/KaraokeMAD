"""Offline device, fallback, cache, CLI and material-plan regression tests."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch, call

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / 'mad'), str(ROOT / 'ui_vendor')]
import engine
import numpy as np
from PIL import Image
import agent_cli
import shot_vision
import vision_backend as vb
import quality
import project_ir as ir


class VisionBackendTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {'images': np.zeros((1, 3, 192, 320), np.float32)}
        self.frame = [np.array([.8], np.float32)]
        devices = patch.object(vb.backends, 'available', return_value=[vb.DML, vb.CPU])
        devices.start()
        self.addCleanup(devices.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.src = self.tmp / 'source.mp4'
        self.src.touch()

    def test_directml_fixed_shape_and_reuse(self):
        ort = Mock()
        session = ort.InferenceSession.return_value
        session.get_providers.return_value = [vb.DML, vb.CPU]
        session.run.return_value = self.frame
        with patch.object(vb.backends, 'runtime', return_value=ort):
            det = vb.Detector('face.onnx')
            det.run(None, self.inputs)
            det.run(None, self.inputs)
            self.assertEqual(ort.InferenceSession.call_count, 1)
            opts = ort.SessionOptions.return_value
            self.assertFalse(opts.enable_mem_pattern)
            self.assertEqual(opts.execution_mode, ort.ExecutionMode.ORT_SEQUENTIAL)
            self.assertEqual(opts.add_free_dimension_override_by_name.call_args_list,
                             [call('batch',1), call('height',192), call('width',320)])
            det.run(None, {'images': np.zeros((1, 3, 320, 192))})
            self.assertEqual(ort.InferenceSession.call_count, 2)
            self.assertEqual(det.report()['used'], [vb.DML])

    def test_explicit_cpu_and_missing_cuda(self):
        for backend in ('cpu', 'cuda'):
            with patch.object(vb, 'open_session') as new:
                notes = []
                new.return_value.run.return_value = self.frame
                det = vb.Detector('face.onnx', backend, notes.append)
                det.run(None, self.inputs)
                new.assert_called_once_with('face.onnx', vb.CPU, None)
                self.assertEqual(any('不可用' in s for s in notes), backend == 'cuda')

    def test_gpu_init_error_run_error_and_invalid_output_retry_same_input(self):
        for failure in ('init', 'run', 'nan'):
            gpu, cpu = Mock(), Mock()
            if failure == 'run':
                gpu.run.side_effect = RuntimeError('device lost')
            else:
                gpu.run.return_value = [np.array([np.nan])]
            cpu.run.return_value = self.frame
            first = OSError('load error') if failure == 'init' else gpu
            with patch.object(vb, 'open_session', side_effect=[first, cpu]) as new:
                det = vb.Detector('face.onnx', 'directml')
                self.assertIs(det.run(None, self.inputs), self.frame)
                self.assertIs(det.run(None, self.inputs), self.frame)
                self.assertEqual(new.call_count, 2)
                self.assertEqual(cpu.run.call_args_list, [call(None, self.inputs)]*2)
                self.assertEqual(det.report()['used'], [vb.CPU])
                self.assertEqual(det.report()['failed'], [vb.DML])
                cpu.run.side_effect = RuntimeError('cpu error')
                with self.assertRaisesRegex(RuntimeError, 'cpu error'):
                    det.run(None, self.inputs)

    def test_reject_silent_provider_switch_and_unknown_device(self):
        with patch.object(vb.backends, 'runtime') as runtime:
            runtime.return_value.InferenceSession.return_value.get_providers.return_value = [vb.CPU]
            with self.assertRaisesRegex(RuntimeError, '未启用'):
                vb.open_session('face.onnx', vb.DML, (1,3,192,320))
        with self.assertRaises(ValueError):
            vb.Detector('face.onnx','unknown')

    def test_cache_device_isolation_and_lazy_load(self):
        lib = {'1-1': dict(source=0, start=0, end=50)}
        Image.new('RGB', (128,88), 'grey').save(self.src.with_name('source_1.jpg'))
        with patch.object(shot_vision.models, 'ready', return_value=True), \
                patch.object(shot_vision.Analyzer, 'describe', return_value=dict(
                    tags=['雨'], faces=0, scene_scores={'雨':.32}, embeddings=[])) as describe, \
                patch.object(shot_vision,'has_text',return_value=False):
            for mode in ('auto', 'cpu', 'cpu', 'auto'):
                config = dict(vision=dict(enabled=True,backend=mode))
                shot_vision.annotate([dict(path=self.src)], lib, config, self.tmp, lambda _:None)
            self.assertEqual(describe.call_count, 2)
            self.assertEqual(vb.cache_version('three-v2','cpu'),'three-v2')
            self.assertNotEqual(vb.cache_version('three-v2','auto'), 'three-v2')

    def test_quality_inherits_or_overrides_without_modifying_project(self):
        plan = dict(duration=2, sources=[dict(path=str(self.src))],
                    cuts=[dict(start=0,length=48,source=0,frame=0,shot='1-1')])
        project = ir.from_legacy_timeline(plan)
        project['metadata']['vision'] = {'backend':'cpu'}
        with patch.object(quality, 'source_check', return_value=[]) as check:
            for choice, expected in [(None,'cpu'),('auto','auto')]:
                report = quality.inspect(project, {}, deep=True, vision_backend=choice)
                self.assertEqual(report['text_detection']['requested'], expected)
                self.assertEqual(check.call_args.kwargs['detector'].backend, expected)
            self.assertEqual(project['metadata']['vision']['backend'],'cpu')

    def test_cli_choices_and_material_dialog_roundtrip(self):
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from PySide6.QtWidgets import QApplication
        from qt_ui.mad_materials import MaterialDialog
        app = QApplication.instance() or QApplication([])
        plan = dict(assets=[dict(path=str(self.src),role='auto')])
        dlg = MaterialDialog(plan)
        self.assertEqual(dlg.backend.currentData(),'auto')
        dlg.backend.setCurrentIndex(dlg.backend.findData('cpu'))
        self.assertIn('不建议', dlg.backend.currentText())
        dlg.vision.setChecked(True)
        saved = dlg.collect()
        self.assertEqual(saved['vision']['backend'],'cpu')
        other = MaterialDialog(saved)
        self.assertEqual(other.backend.currentData(),'cpu')
        dlg.close()
        other.close()
        app.processEvents()
        parser = agent_cli.build_parser()
        for mode in ('cpu','directml','auto','cuda'):
            args = parser.parse_args(['autocut','plan','--audio','a','--output','o','--vision-backend',mode])
            self.assertEqual(args.vision_backend,mode)
            args = parser.parse_args(['quality','p','--frames','--vision-backend',mode])
            self.assertEqual(args.vision_backend,mode)


if __name__ == '__main__':
    unittest.main()
