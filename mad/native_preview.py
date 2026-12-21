"""Small forward-only FFmpeg pipe pool for original high-resolution monitor input.

The monitor still works in the same RGB display size. Keeping the original
decoder open avoids another keyframe seek for every handful of display frames.
There are at most two streams and four queued frames in each stream.
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from queue import Empty, Full, Queue
import os
import subprocess
import threading
import time


SIZE = (640, 360)
FRAME_BYTES = SIZE[0] * SIZE[1] * 3


def large_original_paths(videos) -> set[str]:
    paths = set()
    for video in videos:
        path = str(video.get("path") or "")
        original = str(video.get("original") or path)
        try:
            w, h = int(video.get("width") or 0), int(video.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if path and os.path.normcase(path) == os.path.normcase(original) and max(w, h) >= 3200 and w*h >= 6_000_000:
            paths.add(path)
    return paths


class _Pipe:
    def __init__(self, ffmpeg, flags, path, frame, fps):
        self.path, self.fps, self.next_frame = path, fps, frame
        w, h = SIZE
        # Land slightly before the requested CFR timestamp: e.g. Matroska
        # rounds its millisecond timestamps, so a nearest-frame seek can
        # otherwise skip the target on ticks rounded down.
        timestamp = max(0.0, (frame - .20) / fps)
        cmd = [ffmpeg, "-nostdin", "-loglevel", "error", "-ss", f"{timestamp:.8f}",
               "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn",
               "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black",
               "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
        self.process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        creationflags=flags, bufsize=0)
        self.frames = Queue(maxsize=4)
        self.closed, self.eof = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._reader, name="utatsumugi-raw-monitor", daemon=True)
        self.thread.start()

    def _reader(self):
        try:
            src = self.process.stdout
            while not self.closed.is_set():
                b = bytearray(FRAME_BYTES)
                view = memoryview(b)
                received = 0
                while received < FRAME_BYTES:
                    n = src.readinto(view[received:])
                    if not n:
                        return
                    received += n
                while not self.closed.is_set():
                    try:
                        self.frames.put(b, timeout=.1)
                        break
                    except Full:
                        continue
        except (OSError, ValueError):
            pass
        finally:
            self.eof.set()

    def take(self, *, deadline, immediately=False):
        while not self.closed.is_set():
            try:
                if immediately:
                    frame = self.frames.get_nowait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    frame = self.frames.get(timeout=min(remaining, .10))
            except Empty:
                if immediately or self.eof.is_set():
                    return None
                continue
            self.next_frame += 1
            return frame
        return None

    def close(self):
        self.closed.set()
        # Process handle was created by this object; never find/terminate by name.
        if self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=.40)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=.40)
            except OSError:
                pass
        if self.process.stdout:
            self.process.stdout.close()
        self.thread.join(.2)


class NativePreview:
    MAX_PIPES = 2
    MAX_SKIP = 38

    def __init__(self, ffmpeg, flags, *, pipe_factory=_Pipe):
        self.ffmpeg, self.flags, self.pipe_factory = ffmpeg, flags, pipe_factory
        self._lock = threading.Lock()
        self._pipes: OrderedDict[int, _Pipe] = OrderedDict()
        self._closed = False
        self._native: set[str] = set()
        self.opens = 0

    def set_sources(self, sources: set[str]):
        with self._lock:
            if sources == self._native:
                return
            self._native = set(sources)
            retired = [self._pipes.pop(k) for k, stream in self._pipes.copy().items() if stream.path not in sources]
        for stream in retired:
            stream.close()

    def enabled(self, path) -> bool:
        with self._lock:
            return path in self._native

    def _choose(self, path, frame, fps, *, create):
        rates = max(1.0, float(fps))
        retired = None
        with self._lock:
            if self._closed or path not in self._native:
                return None
            matches = [
                (frame - p.next_frame, key, p)
                for key, p in self._pipes.items()
                if p.path == path and p.fps == rates and 0 <= frame - p.next_frame <= self.MAX_SKIP
                   and not p.closed.is_set() and not (p.eof.is_set() and p.frames.empty())
            ]
            if matches:
                _, key, p = min(matches, key=lambda item: item[0])
                self._pipes.move_to_end(key)
                return p
            if not create:
                return None
            if len(self._pipes) >= self.MAX_PIPES:
                _, retired = self._pipes.popitem(last=False)
        if retired:
            retired.close()
        with self._lock:
            if self._closed or path not in self._native:
                return None
            try:
                p = self.pipe_factory(self.ffmpeg, self.flags, path, frame, rates)
            except OSError:
                return None
            self.opens += 1
            self._pipes[self.opens] = p
            return p

    def warm(self, path, frame, fps):
        if path and Path(path).is_file():
            self._choose(path, frame, fps, create=True)

    def read(self, path, frame, fps, *, immediately=False):
        p = self._choose(path, frame, fps, create=not immediately)
        if p is None:
            return None
        if immediately and p.next_frame != frame:
            return None
        d = time.monotonic() + 3.0
        while p.next_frame <= frame:
            data = p.take(deadline=d, immediately=immediately)
            if data is None:
                if not immediately:
                    self._discard(p)
                return None
        return bytes(data)

    def _discard(self, pipe):
        with self._lock:
            match = next((i for i, p in self._pipes.items() if p is pipe), None)
            if match is not None:
                self._pipes.pop(match)
        if match is not None:
            pipe.close()

    def close(self):
        with self._lock:
            self._closed = True
            streams = list(self._pipes.values())
            self._pipes.clear()
        for stream in streams:
            stream.close()
