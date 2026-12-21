from pathlib import Path
from tempfile import TemporaryDirectory
import queue
import sys
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parent/"mad"))
from native_preview import NativePreview,large_original_paths


class SyntheticPipe:
    def __init__(self, app, flags, path, frame, fps):
        self.path,self.fps,self.next_frame=path,fps,frame
        self.closed,self.eof=threading.Event(),threading.Event()
        self.frames=queue.Queue()
        self.blocked=False

    def take(self, **kwargs):
        if self.blocked:
            return None
        data=str(self.next_frame).encode("ascii")
        self.next_frame+=1
        return data

    def close(self):
        self.closed.set()


class NativeMonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.files=[str(Path(self.tmp.name)/f"{i}.mp4") for i in range(4)]
        for f in self.files:Path(f).touch()
        self.created=[]
        def create(*args):
            p=SyntheticPipe(*args);self.created.append(p);return p
        self.pool=NativePreview("ffmpeg",0,pipe_factory=create)
        self.addCleanup(self.pool.close)
        self.pool.set_sources(set(self.files[:3]))

    def test_only_large_original_video_uses_pipe(self):
        def row(p,o,w,h):return dict(path=p,original=o,width=w,height=h)
        self.assertEqual(large_original_paths([
            row("4k.mkv","4k.mkv",3840,2160),row("proxy.mp4","4k.mkv",3840,2160),
            row("1080p.mov","1080p.mov",1920,1080),row("bad","bad","unknown",0),
            row("vertical","vertical",2160,3840),
        ]),{"4k.mkv","vertical"})

    def test_sequential_scrub_and_cut_preheat_same_input(self):
        p=self.files[0]
        self.assertEqual(self.pool.read(p,10,24000/1001),b"10")
        self.assertEqual(self.pool.read(p,13,24000/1001),b"13")
        self.assertEqual(len(self.created),1)
        self.pool.warm(p,235,24000/1001)
        self.assertEqual(len(self.created),2)
        self.assertEqual(self.pool.read(p,17,24000/1001),b"17")
        self.assertEqual(self.pool.read(p,235,24000/1001),b"235")
        self.assertIsNone(self.pool.read(p,238,24000/1001,immediately=True))
        self.assertEqual(self.pool.read(p,236,24000/1001,immediately=True),b"236")
        self.assertEqual(len(self.created),2)

    def test_retire_inactive_pipe_for_unrelated_cut_and_cleanup(self):
        a,b,c=self.files[:3]
        self.pool.warm(a,10,24)
        self.pool.warm(b,0,24)
        self.pool.read(a,10,24)
        self.pool.warm(c,45,24)
        self.assertTrue(self.created[1].closed.is_set())
        self.assertFalse(self.created[0].closed.is_set())
        self.pool.set_sources({c})
        self.assertTrue(self.created[0].closed.is_set())
        self.pool.close()
        self.assertTrue(all(p.closed.is_set() for p in self.created))
        self.assertIsNone(self.pool.read(c,45,24))

    def test_failed_stream_is_retired_and_can_retry_without_application_failure(self):
        path=self.files[0]
        self.pool.warm(path,345,24)
        self.created[0].blocked=True
        self.assertIsNone(self.pool.read(path,345,24))
        self.assertTrue(self.created[0].closed.is_set())
        self.assertEqual(self.pool.read(path,345,24),b"345")
        self.assertIsNone(self.pool.read(self.files[3],0,24))


if __name__=="__main__":unittest.main()
