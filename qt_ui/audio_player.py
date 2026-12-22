"""Shared lightweight slice/continuous audio audition player for Utatsumugi (歌紡ぎ) Qt workbenches.

Uses Windows native ``winmm.dll`` (``waveOut``) in-memory PCM playback by default for:
- Zero temporary ``.wav`` disk writes (eliminates Defender/antivirus lock errors & SSD churn)
- Live hardware volume adjustment (``waveOutSetVolume``)
- Arbitrary pitch-preserved speeds (0.5x / 0.75x / 1.0x / 1.25x / up to 2.0x)

Automatically falls back to ``winsound`` if ``winmm`` is unavailable or when tests mock ``winsound``.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor

import numpy as np

import audio_tools
from atomic_files import retry_windows_lock

try:
    import winsound
except ImportError:  # pragma: no cover - non-Windows fallback
    winsound = None

_REAL_WINSOUND = winsound
SUPPORTED_SPEEDS: tuple[float, ...] = (0.5, 0.75, 1.0, 1.25)

_WAVE_MAPPER = 0xFFFFFFFF
_WAVE_FORMAT_PCM = 1
_MMSYSERR_NOERROR = 0


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", ctypes.c_uint32),
        ("dwBytesRecorded", ctypes.c_uint32),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_uint32),
        ("dwLoops", ctypes.c_uint32),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


def _load_winmm():
    if sys.platform != "win32":
        return None
    try:
        lib = ctypes.WinDLL("winmm")
        hwaveout_p = ctypes.POINTER(ctypes.c_void_p)
        lib.waveOutOpen.argtypes = [
            hwaveout_p, ctypes.c_uint32, ctypes.POINTER(_WAVEFORMATEX),
            ctypes.c_size_t, ctypes.c_size_t, ctypes.c_uint32,
        ]
        lib.waveOutOpen.restype = ctypes.c_uint32
        lib.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint32]
        lib.waveOutPrepareHeader.restype = ctypes.c_uint32
        lib.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint32]
        lib.waveOutWrite.restype = ctypes.c_uint32
        lib.waveOutReset.argtypes = [ctypes.c_void_p]
        lib.waveOutReset.restype = ctypes.c_uint32
        lib.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint32]
        lib.waveOutUnprepareHeader.restype = ctypes.c_uint32
        lib.waveOutClose.argtypes = [ctypes.c_void_p]
        lib.waveOutClose.restype = ctypes.c_uint32
        lib.waveOutSetVolume.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.waveOutSetVolume.restype = ctypes.c_uint32
        return lib
    except Exception:
        return None


_WINMM = _load_winmm()


class _WinMMWaveOutPlayer:
    """In-memory Windows waveOut PCM player with live volume and zero temp files."""

    def __init__(self, winmm_lib=None) -> None:
        self._lib = _WINMM if winmm_lib is None else winmm_lib
        self._lock = threading.Lock()
        self._handle: ctypes.c_void_p | None = None
        self._buf = None
        self._hdr: _WAVEHDR | None = None
        self._volume: float = 1.0

    @property
    def available(self) -> bool:
        return self._lib is not None

    @staticmethod
    def _volume_word(volume: float) -> int:
        v = max(0.0, min(1.0, float(volume)))
        ch = int(round(v * 0xFFFF))
        return ((ch & 0xFFFF) << 16) | (ch & 0xFFFF)

    def set_volume(self, volume: float) -> None:
        self._volume = max(0.0, min(1.0, float(volume)))
        with self._lock:
            if self._lib is not None and self._handle is not None:
                try:
                    self._lib.waveOutSetVolume(self._handle, self._volume_word(self._volume))
                except Exception:
                    pass

    def play_pcm(self, pcm_bytes: bytes, sample_rate: int = 44100, channels: int = 2) -> bool:
        if self._lib is None or not pcm_bytes:
            return False
        self.stop()
        with self._lock:
            fmt = _WAVEFORMATEX(
                wFormatTag=_WAVE_FORMAT_PCM,
                nChannels=int(channels),
                nSamplesPerSec=int(sample_rate),
                nAvgBytesPerSec=int(sample_rate) * int(channels) * 2,
                nBlockAlign=int(channels) * 2,
                wBitsPerSample=16,
                cbSize=0,
            )
            hwo = ctypes.c_void_p()
            rc = self._lib.waveOutOpen(ctypes.byref(hwo), _WAVE_MAPPER, ctypes.byref(fmt), 0, 0, 0)
            if rc != _MMSYSERR_NOERROR or not hwo.value:
                return False
            buf = ctypes.create_string_buffer(pcm_bytes, len(pcm_bytes))
            hdr = _WAVEHDR(
                lpData=ctypes.cast(buf, ctypes.c_void_p),
                dwBufferLength=len(pcm_bytes),
                dwBytesRecorded=0,
                dwUser=0,
                dwFlags=0,
                dwLoops=0,
                lpNext=None,
                reserved=0,
            )
            try:
                self._lib.waveOutSetVolume(hwo, self._volume_word(self._volume))
                if self._lib.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != _MMSYSERR_NOERROR:
                    self._lib.waveOutClose(hwo)
                    return False
                if self._lib.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != _MMSYSERR_NOERROR:
                    self._lib.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    self._lib.waveOutClose(hwo)
                    return False
            except Exception:
                try:
                    self._lib.waveOutClose(hwo)
                except Exception:
                    pass
                return False
            self._handle = hwo
            self._buf = buf
            self._hdr = hdr
            return True

    def stop(self) -> None:
        with self._lock:
            hwo = self._handle
            hdr = self._hdr
            self._handle = None
            self._hdr = None
            if self._lib is not None and hwo is not None:
                try:
                    self._lib.waveOutReset(hwo)
                except Exception:
                    pass
                if hdr is not None:
                    try:
                        self._lib.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    except Exception:
                        pass
                try:
                    self._lib.waveOutClose(hwo)
                except Exception:
                    pass
            self._buf = None


class SliceAuditionPlayer:
    """Fast in-memory PCM audition player (winmm waveOut with winsound fallback), volume & multi-speed."""

    SAMPLE_RATE = 44100

    def __init__(self, *, backend: str = "auto") -> None:
        self._playing = False
        self._start_sec = 0.0
        self._end_sec = 0.0
        self._speed = 1.0
        self._volume = 1.0
        self._wall_t0 = 0.0
        self._temp_files: list[Path] = []
        self._idx = 0
        self._pcm_key: tuple[str, int, int] | None = None
        self._pcm: np.ndarray | None = None
        self._pcm_lock = threading.Lock()
        self._audio_duration: float = 0.0
        self._loader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audition")
        self._pending = None
        self._closed = False
        self._backend_pref = backend
        self._backend_used = "winmm"
        self.last_error = ""
        self._winmm = _WinMMWaveOutPlayer()

    def load_async(self, work) -> None:
        """Serialize track changes and discard any queued, superseded selection."""
        if self._closed:
            return
        if self._pending is not None:
            self._pending.cancel()
        self._pending = self._loader.submit(work)

    @property
    def is_playing(self) -> bool:
        if self._playing and self.current_time() >= self._end_sec:
            self._playing = False
        return self._playing

    @property
    def duration_sec(self) -> float:
        return self._audio_duration

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def backend_name(self) -> str:
        return self._backend_used

    def set_volume(self, volume: float) -> None:
        self._volume = max(0.0, min(1.0, float(volume)))
        self._winmm.set_volume(self._volume)

    def _use_winmm(self) -> bool:
        if self._backend_pref == "winsound":
            return False
        if self._backend_pref == "winmm":
            return self._winmm.available
        # If a test monkeypatched module-level winsound to silence playback, honor it.
        if winsound is not _REAL_WINSOUND:
            return False
        return self._winmm.available

    def _next_temp(self) -> Path:
        if len(self._temp_files) < 2:
            fd, name = tempfile.mkstemp(prefix="uta_audition_", suffix=".wav")
            os.close(fd)
            p = Path(name)
            self._temp_files.append(p)
            self._idx = len(self._temp_files) - 1
            return p
        self._idx = (self._idx + 1) % len(self._temp_files)
        return self._temp_files[self._idx]

    def preload(self, audio_path: str | Path) -> float:
        """Decode and cache 44.1kHz stereo int16 PCM for instant low-latency slicing."""
        p = Path(audio_path)
        if not p.is_file():
            return 0.0
        st = p.stat()
        key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
        with self._pcm_lock:
            if self._pcm_key == key and self._pcm is not None:
                return len(self._pcm) / self.SAMPLE_RATE
        pcm = audio_tools.decode_stereo_i16(p, sample_rate=self.SAMPLE_RATE)
        dur = len(pcm) / self.SAMPLE_RATE if len(pcm) else 0.0
        with self._pcm_lock:
            self._pcm_key = key
            self._pcm = pcm
            self._audio_duration = dur
        return dur

    def _get_cached_pcm(self, audio_path: Path) -> np.ndarray | None:
        try:
            st = audio_path.stat()
        except OSError:
            return None
        key = (str(audio_path.resolve()), st.st_size, st.st_mtime_ns)
        with self._pcm_lock:
            if self._pcm_key == key and self._pcm is not None:
                return self._pcm
        return None

    def _play_pcm_bytes(self, pcm_bytes: bytes) -> bool:
        if not pcm_bytes:
            return False
        if self._use_winmm():
            self._winmm.set_volume(self._volume)
            if self._winmm.play_pcm(pcm_bytes, sample_rate=self.SAMPLE_RATE, channels=2):
                self._backend_used = "winmm"
                return True
        if winsound is None:
            self.last_error = "无法打开音频输出设备，请检查 Windows 播放设备。"
            return False
        data = pcm_bytes
        if self._volume < 0.999:
            arr = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) * self._volume
            data = np.clip(arr, -32768, 32767).astype("<i2").tobytes()
        try:
            tmp = self._next_temp()
            # Retry only the open. Never repeat playback or replay a partial write.
            with retry_windows_lock(tmp.open, "wb") as stream, wave.open(stream, "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(self.SAMPLE_RATE)
                wf.writeframes(data)
        except (OSError, wave.Error) as exc:
            self.last_error = f"无法写入试听临时文件，请检查磁盘空间和目录权限。{exc}"
            return False
        try:
            flags = winsound.SND_FILENAME | winsound.SND_ASYNC
            if winsound is _REAL_WINSOUND:
                flags |= winsound.SND_NODEFAULT
            winsound.PlaySound(str(tmp), flags)
            self._backend_used = "winsound"
            return True
        except (OSError, RuntimeError) as exc:
            self.last_error = f"无法播放试听音频，请检查 Windows 播放设备。{exc}"
            return False

    def _decode_atempo_pcm(self, p: Path, start_sec: float, end_sec: float | None, speed: float) -> bytes | None:
        cmd = [
            audio_tools.FFMPEG,
            "-nostdin",
            "-hide_banner",
            "-loglevel", "error",
            "-ss", f"{start_sec:.3f}",
        ]
        if end_sec is not None:
            cmd += ["-t", f"{max(0.25, float(end_sec) - start_sec):.3f}"]
        cmd += ["-i", str(p)]
        if abs(speed - 1.0) >= 0.01:
            cmd += ["-af", f"atempo={speed:.3f}"]
        cmd += ["-ac", "2", "-ar", str(self.SAMPLE_RATE), "-f", "s16le", "-"]
        try:
            res = subprocess.run(cmd, capture_output=True, check=True, creationflags=audio_tools.FLAGS, timeout=20)
            raw = res.stdout
            # Align to 4-byte stereo int16 frame boundary
            rem = len(raw) % 4
            return raw[:-rem] if rem else raw
        except Exception:
            return None

    def play_window(
        self,
        audio_path: str | Path,
        start_sec: float,
        end_sec: float | None = None,
        speed: float = 1.0,
    ) -> bool:
        self.stop()
        self.last_error = ""
        if not audio_path:
            self.last_error = "请先选择试听音频。"
            return False
        if not self._use_winmm() and winsound is None:
            self.last_error = "未找到可用的音频播放后端，请检查 Windows 播放设备。"
            return False
        p = Path(audio_path)
        if not p.is_file():
            self.last_error = f"找不到音频文件，请重新选择。{p.name}"
            return False

        start_sec = max(0.0, float(start_sec))
        speed = max(0.5, min(2.0, float(speed)))

        # Fast path: 1.0x from cached stereo int16 PCM (zero disk writes with winmm)
        if abs(speed - 1.0) < 0.01:
            speed = 1.0
            pcm = self._get_cached_pcm(p)
            if pcm is None:
                try:
                    self.preload(p)
                    pcm = self._get_cached_pcm(p)
                except Exception:
                    pcm = None
            if pcm is not None and len(pcm) > 0:
                total_dur = len(pcm) / self.SAMPLE_RATE
                self._audio_duration = total_dur
                i0 = min(len(pcm), max(0, int(round(start_sec * self.SAMPLE_RATE))))
                if end_sec is None:
                    i1 = len(pcm)
                else:
                    i1 = min(len(pcm), max(i0 + int(0.15 * self.SAMPLE_RATE), int(round(float(end_sec) * self.SAMPLE_RATE))))
                if i1 <= i0:
                    self.last_error = "播放位置已到音频末尾，请向前移动播放头或检查歌词时间。"
                    return False
                chunk = pcm[i0:i1]
                if not self._play_pcm_bytes(chunk.tobytes()):
                    return False
                self._playing = True
                self._start_sec = i0 / self.SAMPLE_RATE
                self._end_sec = i1 / self.SAMPLE_RATE
                self._speed = 1.0
                self._wall_t0 = time.perf_counter()
                return True

        # Multi-speed (0.5x / 0.75x / 1.25x / etc.) or uncached fallback via FFmpeg pipe -> RAM PCM
        raw_pcm = self._decode_atempo_pcm(p, start_sec, end_sec, speed)
        if not raw_pcm:
            self.last_error = "无法解码所选片段，请检查音频、播放位置和 FFmpeg。"
            return False
        n_frames = len(raw_pcm) // 4
        dur = (n_frames / self.SAMPLE_RATE) * speed
        if dur <= 0:
            return False
        if not self._play_pcm_bytes(raw_pcm):
            return False
        self._playing = True
        self._start_sec = start_sec
        self._end_sec = start_sec + dur
        if end_sec is None:
            self._audio_duration = self._end_sec
        self._speed = speed
        self._wall_t0 = time.perf_counter()
        return True

    def current_time(self) -> float:
        if not self._playing:
            return self._start_sec
        cur = self._start_sec + (time.perf_counter() - self._wall_t0) * self._speed
        if cur >= self._end_sec:
            self._playing = False
            # A second position query before the UI's next tick must stay at EOF.
            self._start_sec = self._end_sec
            return self._end_sec
        return cur

    def stop(self) -> None:
        self._playing = False
        self._winmm.stop()
        if winsound is not None:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except RuntimeError:
                pass

    def cleanup(self) -> None:
        self.stop()
        self._closed = True
        self._loader.shutdown(wait=True, cancel_futures=True)
        self._pending = None
        with self._pcm_lock:
            self._pcm = None
            self._pcm_key = None
            self._audio_duration = 0.0
        for p in self._temp_files:
            try:
                retry_windows_lock(p.unlink, missing_ok=True)
            except OSError:
                pass
        self._temp_files.clear()
