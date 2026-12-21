"""Real short FFmpeg fixtures for drag-and-drop soundtrack import."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
for subdir in ("mad", "vendor", "audio_vendor", "ui_vendor"):
    sys.path.insert(0, str(Path(__file__).resolve().parent / subdir))

import numpy as np
from PySide6 import QtCore, QtWidgets
import workflow_state as ws
from qt_ui import video_audio as va
from qt_ui.shell import UtatsumugiWindow


class TestVideoAudio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        pref = patch.object(ws, "remember_project")
        pref.start()
        self.addCleanup(pref.stop)
        self.ctx = ws.ProjectContext()

    def video(self, tracks=1):
        video = self.root / f"映像 {tracks}.mkv"
        args = ["-f", "lavfi", "-i", "color=s=64x64:d=1"]
        for i in range(tracks):
            args += ["-itsoffset", str(i * .25), "-f", "lavfi", "-i",
                     f"sine=frequency={440*(i+1)}:duration=0.75:sample_rate=48000"]
        for i in range(tracks+1):
            args += ["-map", str(i)]
        subprocess.run([va.audio_tools.FFMPEG, "-loglevel", "error", *args,
                        "-c:a", "pcm_s16le", str(video)], check=True, creationflags=va.audio_tools.FLAGS)
        return video

    def test_stream_choice_offset_collision_and_project_reopen(self):
        video = self.video(2)
        self.ctx.create_project(self.root / "project")
        folder = self.ctx.project_dir / "audio"
        folder.mkdir(exist_ok=True)
        existing = folder / f"{video.stem} - 音轨2.wav"
        existing.write_bytes(b"existing")
        def pick(parent, path, streams, previous):
            self.assertEqual(list(streams), [1, 2])
            return 2
        with patch.object(va, "_pick", pick):
            wav = va.import_audio(None, self.ctx, video)
        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertEqual(wav.parent, folder)
        with wave.open(str(wav)) as f:
            self.assertEqual((f.getframerate(), f.getnchannels()), (48000, 2))
            pcm = np.frombuffer(f.readframes(f.getnframes()), "<i2")[::2]
        self.assertFalse(pcm[:11000].any())
        self.assertAlmostEqual(np.argmax(pcm != 0), 12000, delta=48)
        self.assertAlmostEqual(len(pcm), 48000, delta=50)
        other = ws.ProjectContext()
        other.open_project(self.ctx.project_file)
        self.assertEqual(other.primary_audio(), str(wav))
        self.assertEqual(other.get_extra("video_audio")["stream"], 2)
        self.assertEqual(other.get_extra("karaoke_video")["path"], str(video))

    def test_cancel_no_audio_and_save_failure_leave_audio_intact(self):
        self.ctx.create_project(self.root / "project")
        old = self.root / "old.wav"
        old.write_bytes(b"original")
        self.ctx.update(source_audio=str(old), vocals_audio=str(old), audio_sync={"offset": 2})
        with self.assertRaisesRegex(ValueError, "没有音轨"):
            va.import_audio(None, self.ctx, self.video(0))
        video = self.video()
        with patch.object(va, "_pick", side_effect=va.Cancelled), self.assertRaises(va.Cancelled):
            va.import_audio(None, self.ctx, video)
        with patch.object(va, "_pick", return_value=1), patch.object(self.ctx, "save", side_effect=OSError), self.assertRaises(OSError):
            va.import_audio(None, self.ctx, video)
        self.assertEqual(self.ctx.source_audio, str(old))
        self.assertEqual(self.ctx.vocals_audio, str(old))
        self.assertEqual(self.ctx.audio_sync, {"offset": 2})
        self.assertEqual(list(self.root.rglob("*.wav")), [old])
        self.assertEqual(old.read_bytes(), b"original")

    def test_audition_and_switch_existing_soundtrack(self):
        from unittest.mock import Mock
        video = self.video(2)
        old = self.root / "old.wav"
        old.write_bytes(b"original")
        self.ctx.update(source_audio=str(old), vocals_audio=str(old), audio_sync={"offset": 1})
        play = Mock(return_value=True)
        def select():
            dlg = self.app.activeModalWidget()
            combo = dlg.findChild(QtWidgets.QComboBox)
            combo.setCurrentIndex(1)
            next(b for b in dlg.findChildren(QtWidgets.QPushButton) if "试听" in b.text()).click()
            dlg.accept()
        original_pick = va._pick
        def choose(*args):
            QtCore.QTimer.singleShot(30, select)
            return original_pick(*args)
        with patch.object(va, "_pick", choose), patch.object(va.SliceAuditionPlayer, "play_window", play):
            wav = va.import_audio(None, self.ctx, video)
        play.assert_called_once()
        self.assertFalse(play.call_args.args[0].exists())
        self.assertEqual(self.ctx.get_extra("video_audio")["stream"], 2)
        self.assertEqual(self.ctx.source_audio, str(wav))
        self.assertEqual((self.ctx.vocals_audio, self.ctx.audio_sync), ("", {}))
        self.assertEqual(self.ctx.get_extra("previous_audio")["source_audio"], str(old))
        self.assertEqual(old.read_bytes(), b"original")

    def test_cancel_running_encoder(self):
        def reject():
            dlg = self.app.activeModalWidget()
            if dlg:
                dlg.reject()
        QtCore.QTimer.singleShot(80, reject)
        with self.assertRaises(va.Cancelled):
            va._run(None, ["-re", "-f", "lavfi", "-i", "sine=d=3", "-f", "null", "-"], "test")

    def test_long_mad_playback_respects_track_trim_and_offset(self):
        player = va.audio_tools.AudioPlaybackController()
        self.addCleanup(player.cleanup)
        player.SAMPLE_RATE = 100
        pcm = np.repeat(np.arange(19000, dtype=np.int16)[:, None], 2, axis=1)
        track = dict(path=__file__, source_in_sec=4, offset_sec=2, duration_sec=185)
        with patch.object(va.audio_tools, "winsound") as sound, patch.object(player, "_load_pcm", return_value=pcm):
            self.assertTrue(player.play_from(1, [track], 185))
            with wave.open(sound.PlaySound.call_args.args[0]) as f:
                data = np.frombuffer(f.readframes(f.getnframes()), "<i2")[::2]
            self.assertEqual(len(data), 18400)
            self.assertFalse(data[:100].any())
            np.testing.assert_array_equal(data[100:18200], pcm[400:18500, 0])
            self.assertFalse(data[18200:].any())
            with patch.object(va.audio_tools.time, "perf_counter", return_value=player._start_wall + 181):
                self.assertAlmostEqual(player.current_time(), 182)
                self.assertTrue(player.is_playing)
            player.stop()

    def test_drop_to_lyrics_and_audio_priority(self):
        video = self.video()
        win = UtatsumugiWindow(initial_step="audio")
        self.addCleanup(win.close)
        audio = win.get_page("audio")
        audio.btn_sep.setEnabled(False)
        for step in ("nicokara", "timing", "lyrics"):
            win.go_to(step)
        lyrics = win.get_page("lyrics")
        self.addCleanup(lyrics.edit.clear)
        lyrics.edit.setPlainText("기억과 음악")
        with patch.object(va, "_pick", wraps=va._pick) as pick:
            lyrics._on_editor_files_dropped([str(video)])
            self.assertEqual(pick.call_count, 1)
        wav = win.ctx.source_audio
        self.assertTrue(Path(wav).is_file())
        self.assertEqual(win.current_step_id, "lyrics")
        self.assertEqual(win.ctx.mad_videos, [str(video)])
        self.assertEqual(lyrics.dual_preview.audio_path, wav)
        self.assertEqual(audio.f_main_src.path(), wav)
        audio._on_sep_done(dict(src="old.wav", import_only=False, instrumental="inst.wav", vocals="old_voc.wav"), "")
        self.assertEqual(win.ctx.source_audio, wav)
        self.assertFalse(win.ctx.vocals_audio)
        workbench = win.get_page("timing").workbench
        self.assertEqual(workbench.audio_path, wav)
        self.assertEqual(win.get_page("nicokara").karaoke.selected_audio_path(), wav)
        workbench._on_bg_done("waveform", {"path": "old.wav"}, "")
        self.assertNotEqual(workbench.waveform, {"path": "old.wav"})
        with patch.object(va, "import_audio") as extract:
            win.import_paths([str(video), str(self.video(0))], preserve_step=True)
            lyrics._on_editor_files_dropped([str(video), wav])
            extract.assert_not_called()
        self.assertEqual(win.ctx.source_audio, wav)
        self.assertEqual(lyrics.edit.toPlainText(), "기억과 음악")
        from qt_ui.mad_editor import _AutoCutDialog
        auto = _AutoCutDialog(win.ctx, win)
        self.assertEqual(auto.f_audio.path(), wav)
        self.assertIn(str(video), auto.videos)
        auto.close()
        from PySide6.QtTest import QTest
        for _ in range(150):
            QTest.qWait(20)
            if (workbench.waveform and lyrics.dual_preview._audio_dur
                    and win.get_page("nicokara").karaoke._audio_player.duration_sec):
                break
        self.assertEqual(workbench.waveform["path"], wav)


if __name__ == "__main__":
    unittest.main()
