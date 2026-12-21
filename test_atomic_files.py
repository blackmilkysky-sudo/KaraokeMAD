from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import time
import unittest
from unittest.mock import call, patch

from atomic_files import publish_new_files, write_json_atomic


class AtomicWriteTests(unittest.TestCase):
    def test_publish_collision_rolls_back_only_new_outputs(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            stage = root / 'stage'
            stage.mkdir()
            for name in ('on.mp4', 'off.mp4', 'chorus.mp4'):
                (stage / name).write_bytes(b'new')
            (root / 'off.mp4').write_bytes(b'original')
            with self.assertRaises(FileExistsError):
                publish_new_files(stage, root, ['on.mp4', 'off.mp4', 'chorus.mp4'])
            self.assertEqual((root / 'off.mp4').read_bytes(), b'original')
            self.assertFalse((root / 'on.mp4').exists())
            self.assertFalse((root / 'chorus.mp4').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing violations')
    def test_publish_retries_busy_rename(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            stage = root / 'stage'
            stage.mkdir()
            (stage / 'on.mp4').write_bytes(b'video')
            actual = Path.rename
            def rename(src, dst):
                if op.call_count == 1:
                    busy = PermissionError()
                    busy.winerror = 32
                    raise busy
                return actual(src, dst)
            with patch.object(Path, 'rename', autospec=True, side_effect=rename) as op:
                publish_new_files(stage, root, ['on.mp4'])
            self.assertEqual(op.call_count, 2)
            self.assertEqual((root / 'on.mp4').read_bytes(), b'video')

    def test_invalid_model_cleanup_retries_without_hiding_validation(self):
        import io
        import model_kit
        with TemporaryDirectory() as folder:
            actual = Path.unlink
            def unlink(src, **kwargs):
                if op.call_count == 1:
                    busy = PermissionError()
                    busy.winerror = 32
                    raise busy
                return actual(src, **kwargs)
            with patch.object(model_kit, 'FOLDER', Path(folder)), \
                    patch.object(model_kit, 'candidate_urls', return_value=['https://example.invalid/vocab.json']), \
                    patch.object(model_kit, 'urlopen', return_value=io.BytesIO(b'invalid')), \
                    patch.object(Path, 'unlink', autospec=True, side_effect=unlink) as op:
                with self.assertRaisesRegex(RuntimeError, '校验失败'):
                    model_kit.install([model_kit.VOCAB], lambda *_: None)
            self.assertEqual(op.call_count, 2)
            self.assertFalse(list(Path(folder).iterdir()))

    def test_windows_busy_then_released(self):
        real_replace = Path.replace
        actual_locks = []

        def retry(pending, target):
            if replace.call_count <= 2:
                self.assertEqual(target.read_bytes(), b'original')
                busy = PermissionError()
                busy.winerror = 32 if replace.call_count == 1 else 5
                raise busy
            try:
                return real_replace(pending, target)
            except PermissionError as exc:
                # The real file may still be locked after the two simulated failures.
                self.assertIn(getattr(exc, 'winerror', None), (5, 32, 33))
                actual_locks.append(exc.winerror)
                raise

        with TemporaryDirectory() as folder:
            dest = Path(folder)/'settings.json'
            dest.write_bytes(b'original')
            # Observe only the writer's delays and let real Windows locks expire.
            with patch.object(Path, 'replace', autospec=True, side_effect=retry) as replace, \
                    patch('atomic_files.time', wraps=time) as clock:
                write_json_atomic(dest, {'title':'空'})
                self.assertEqual(replace.call_count, 3 + len(actual_locks))
                delays = (.02, .04, .08, .16, .32)[:2 + len(actual_locks)]
                self.assertEqual(clock.sleep.call_args_list, [call(delay) for delay in delays])
            self.assertEqual(json.loads(dest.read_bytes()), {'title':'空'})
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_persistent_lock_and_other_errors_preserve_original(self):
        with TemporaryDirectory() as folder:
            dest = Path(folder)/'runner_state.json'
            dest.write_bytes(b'original')
            for code, expected in ((32, 6), (123, 1)):
                error = PermissionError()
                error.winerror = code
                with patch.object(Path, 'replace', side_effect=error) as replace, \
                        patch('atomic_files.time'), self.assertRaises(PermissionError):
                    write_json_atomic(dest, {'new':True})
                self.assertEqual(replace.call_count, expected)
                self.assertEqual(dest.read_bytes(), b'original')
                self.assertEqual(list(dest.parent.iterdir()), [dest])
