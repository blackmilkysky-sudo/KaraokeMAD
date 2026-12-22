import hashlib
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import adobe_pcm


class AdobePCMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = adobe_pcm.audit._resolve_ffmpeg()
        if not cls.ffmpeg:
            raise unittest.SkipTest("FFmpeg not installed")

    def make(self, folder, suffix, fmt, fps="60", duration="1.5", mix_duration="1.5"):
        picture = folder / "短视频.mp4"
        mix = folder / ("混音" + suffix)

        def run(*args):
            subprocess.run([self.ffmpeg, "-nostdin", "-v", "error", *args], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        run("-f", "lavfi", "-i", f"testsrc2=size=160x96:rate={fps}:duration={duration}",
            "-f", "lavfi", "-i", f"sine=f=233:r=48000:d={duration}",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(picture))
        run("-f", "lavfi", "-i", f"sine=f=557:r=48000:d={mix_duration}",
            "-ac", "2", "-c:a", fmt, str(mix))
        return picture, mix

    @staticmethod
    def _hash(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_real_aiff_60000_over_1001_same_frames_replace_audio_and_preserve_sources(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            video, mix = self.make(folder, ".aif", "pcm_s24be", fps="60000/1001")
            hashes = [self._hash(p) for p in (video, mix)]
            result = adobe_pcm.remux_adobe_pcm(video, mix, folder)
            self.assertEqual(result["video"]["fps"], "60000/1001")
            self.assertEqual(result["video"]["decoded_frames"], 90)
            self.assertEqual(result["pcm"]["codec"], "pcm_s24le")
            self.assertEqual(hashes, [self._hash(p) for p in (video, mix)])
            self.assertTrue(Path(result["output"]).is_file())

    def test_repeat_chooses_new_output_and_never_overwrites(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            video, mix = self.make(folder, ".wav", "pcm_s16le")
            first = Path(adobe_pcm.remux_adobe_pcm(video, mix, folder)["output"])
            initial = self._hash(first)
            again = Path(adobe_pcm.remux_adobe_pcm(video, mix, folder)["output"])
            self.assertNotEqual(first, again)
            self.assertEqual(initial, self._hash(first))
            self.assertIn(".r002.", again.name)
            self.assertFalse(list(folder.glob(".utatsumugi-pcm-*")))

    def test_wrong_range_and_late_cancel_do_not_publish(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            video, mix = self.make(folder, ".wav", "pcm_s16le", mix_duration="1")
            with self.assertRaisesRegex(ValueError, "一帧"):
                adobe_pcm.remux_adobe_pcm(video, mix, folder)
            self.assertFalse(list(folder.glob("*.mkv")))
        with TemporaryDirectory() as name:
            folder = Path(name)
            video, mix = self.make(folder, ".wav", "pcm_s16le")
            cancelled = False

            def stop_when_staged(message):
                nonlocal cancelled
                if "封装前后" in message:
                    cancelled = True

            with self.assertRaises(InterruptedError):
                adobe_pcm.remux_adobe_pcm(video, mix, folder,
                                           progress=stop_when_staged, cancelled=lambda: cancelled)
            self.assertFalse(list(folder.glob("*.mkv")))
            self.assertFalse(list(folder.glob(".utatsumugi-pcm-*")))

    def test_changed_source_refuses_to_publish(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            video, mix = self.make(folder, ".wav", "pcm_s16le")
            stamp = adobe_pcm._stamp
            counts = {}

            def new_ending(path):
                counts[path] = counts.get(path, 0) + 1
                values = stamp(path)
                if path == mix and counts[path] > 1:
                    return (*values[:-1], values[-1] + 1)
                return values

            with patch.object(adobe_pcm, "_stamp", side_effect=new_ending):
                with self.assertRaisesRegex(ValueError, "有改动"):
                    adobe_pcm.remux_adobe_pcm(video, mix, folder)
            self.assertFalse(list(folder.glob("*.mkv")))
