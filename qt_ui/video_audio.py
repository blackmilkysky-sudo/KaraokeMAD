"""Drop a song video, audition a stream and bind its PCM audio to the project."""
from __future__ import annotations

import re
import tempfile
import wave
from pathlib import Path

from PySide6 import QtCore, QtWidgets

import audio_tools
from qt_ui.audio_player import SliceAuditionPlayer


class Cancelled(Exception):
    pass


def _run(parent, args, title, *, probe=False):
    """Allow cancellation while FFmpeg runs. Reap it before deleting any WAV."""
    dlg = QtWidgets.QDialog(parent)
    dlg.setWindowTitle(title)
    layout = QtWidgets.QVBoxLayout(dlg)
    layout.addWidget(QtWidgets.QLabel(title))
    bar = QtWidgets.QProgressBar()
    bar.setRange(0, 0)
    bar.setMinimumWidth(340)
    layout.addWidget(bar)
    buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
    buttons.rejected.connect(dlg.reject)
    layout.addWidget(buttons)
    process = QtCore.QProcess(dlg)
    process.finished.connect(dlg.accept)
    process.errorOccurred.connect(dlg.accept)
    command = ["-hide_banner", "-nostdin", "-nostats", *args]
    QtCore.QTimer.singleShot(0, dlg, lambda: process.start(audio_tools.FFMPEG, command))
    try:
        if not dlg.exec():
            process.kill()
            process.waitForFinished()
            raise Cancelled
        log = bytes(process.readAllStandardError()).decode("utf-8", "replace")
        if process.error() != QtCore.QProcess.ProcessError.UnknownError:
            raise OSError(process.errorString())
        # A probe with only -i terminates with "no output file specified".
        if process.exitCode() and not (probe and "Input #0," in log):
            raise OSError(log.strip()[-400:] or "FFmpeg 无法读取视频")
        return log
    finally:
        dlg.deleteLater()


def audio_streams(log):
    """Use absolute stream numbers, including files with subtitles or cover art."""
    streams = {}
    for line in log.splitlines():
        m = re.match(r"^\s*Stream #0:(\d+)(?:\[[^]]+\])?(?:\(([^)]*)\))?: Audio:\s*(.*)", line)
        if m:
            number, lang, info = m.groups()
            label = f"#{number}  {lang or 'und'}  ·  {info}"
            streams[int(number)] = label
    return streams


def _decode(parent, video, stream, wav, *, preview=False):
    # Preserve a delayed stream start as silence so that lyric timestamps
    # stay relative to the video timeline, including non-zero container PTS.
    args = ["-loglevel", "error", "-xerror", "-copyts", "-start_at_zero", "-i", str(video),
            "-map", f"0:{stream}", "-vn", "-sn", "-dn", "-map_metadata", "-1",
            "-af", "aresample=48000:async=1:first_pts=0", "-ac", "2", "-c:a", "pcm_s16le"]
    if preview:
        args.extend(["-t", "12"])
    _run(parent, [*args, "-n", str(wav)], "准备试听…" if preview else "正在提取视频音轨…")
    try:
        with wave.open(str(wav), "rb") as sound:
            if not sound.readframes(1):
                raise ValueError("音轨为空")
    except (wave.Error, EOFError) as exc:
        raise ValueError("音轨解码失败") from exc


def _pick(parent, video, streams, previous):
    if len(streams) == 1 and not previous:
        return next(iter(streams))
    dlg = QtWidgets.QDialog(parent)
    dlg.setWindowTitle("选择视频音轨")
    layout = QtWidgets.QVBoxLayout(dlg)
    layout.addWidget(QtWidgets.QLabel(video.name))
    if previous:
        label = QtWidgets.QLabel(
            f"当前音源为 {Path(previous).name}。换用视频音轨将解除原分轨和对齐绑定，保留磁盘文件。")
        label.setWordWrap(True)
        layout.addWidget(label)
    combo = QtWidgets.QComboBox()
    for stream, label in streams.items():
        combo.addItem(label, stream)
        if "(default)" in label:
            combo.setCurrentIndex(combo.count() - 1)
    layout.addWidget(combo)
    row = QtWidgets.QHBoxLayout()
    layout.addLayout(row)
    play = QtWidgets.QPushButton("试听前 12 秒")
    skip = QtWidgets.QPushButton("仅作视频素材")
    use = QtWidgets.QPushButton("换用音轨" if previous else "提取音轨")
    for button in (play, skip, use):
        row.addWidget(button)
    skip.clicked.connect(dlg.reject)
    use.clicked.connect(dlg.accept)
    skip.setDefault(True)
    player = SliceAuditionPlayer()
    combo.currentIndexChanged.connect(player.stop)
    with tempfile.TemporaryDirectory() as tmp:
        def audition():
            player.stop()
            stream = combo.currentData()
            wav = Path(tmp) / f"{stream}.wav"
            try:
                if not wav.exists():
                    _decode(dlg, video, stream, wav, preview=True)
                if not player.play_window(wav, 0):
                    raise OSError("无法启动试听")
            except (Cancelled, OSError, ValueError) as exc:
                wav.unlink(missing_ok=True)
                if not isinstance(exc, Cancelled):
                    QtWidgets.QMessageBox.warning(dlg, "试听失败", str(exc))
        play.clicked.connect(audition)
        try:
            if not dlg.exec():
                raise Cancelled
            return combo.currentData()
        finally:
            player.cleanup()
            dlg.deleteLater()


def import_audio(parent, ctx, video):
    video = Path(video).resolve(strict=True)
    log = _run(parent, ["-i", str(video)], "正在检查视频音轨…", probe=True)
    streams = audio_streams(log)
    if not streams:
        raise ValueError("视频没有音轨，已保留为 MAD 素材。")
    fields = ("source_audio", "vocals_audio", "instrumental_audio", "chorus_audio")
    previous = {name: getattr(ctx, name) for name in fields}
    project = ctx.project_file
    stream = _pick(parent, video, streams, next(filter(bool, previous.values()), ""))
    folder = ctx.project_dir / "audio" if ctx.project_dir else video.parent
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        staged = Path(tmp) / "audio.wav"
        _decode(parent, video, stream, staged)
        if project != ctx.project_file or any(getattr(ctx, k) != v for k, v in previous.items()):
            raise ValueError("提取期间工程或音源已改变，请重新拖入。")
        # Reserve an unused name before publishing the finished waveform.
        stem = f"{video.stem} - 音轨{stream}"
        wav = folder / f"{stem}.wav"
        suffix = 1
        while True:
            try:
                wav.touch(exist_ok=False)
                break
            except FileExistsError:
                suffix += 1
                wav = folder / f"{stem} ({suffix}).wav"
        try:
            from atomic_files import retry_windows_lock

            retry_windows_lock(staged.replace, wav)
            extras = dict(ctx.extras)
            extras["video_audio"] = dict(video=str(video), stream=stream, path=str(wav))
            extras["karaoke_video"] = dict(path=str(video), source=ctx.exports.get("mad_video", ""))
            if any(previous.values()):
                extras["previous_audio"] = dict(previous, audio_sync=ctx.audio_sync)
            title = video.stem if ctx.song_title in ("", "未命名工程") else ctx.song_title
            ctx.update(require_save=True, song_title=title, source_audio=str(wav), vocals_audio="",
                       instrumental_audio="", chorus_audio="", audio_sync={}, extras=extras)
        except Exception:
            try:
                from atomic_files import retry_windows_lock
                retry_windows_lock(wav.unlink, missing_ok=True)
            except OSError:
                pass
            raise
    return wav
