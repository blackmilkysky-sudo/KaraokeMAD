"""Offline regression tests for Gemini Batch 10 (AD: playback positioning, AE: delivery track identity, AF: portable relocation).

Strictly isolated offline tests: no real audio device, no timers/sleep, no real encoding,
no external software launches, no network, and no reads/writes to user profile or user projects.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

import auto_timing as at
from atomic_files import retry_windows_lock
import delivery
import delivery_audit
import lyric_files
import nle_launcher
import ort_backend
import singing
import timing_bridge
import workflow_state as ws
from qt_ui import audio_player, karaoke_studio, workflow_tools
from qt_ui.karaoke_studio import Delivery
from qt_ui.settings_dialog import SettingsDialog
from qt_ui.timing_editor import SyllableRibbonWorkbench


def _ensure_qt() -> QtWidgets.QApplication:
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication(["test_gemini_batch10"])


def _mouse_event(
    ev_type: QtCore.QEvent.Type,
    pt: QtCore.QPointF,
    button: QtCore.Qt.MouseButton,
    buttons: QtCore.Qt.MouseButton,
) -> QtGui.QMouseEvent:
    return QtGui.QMouseEvent(
        ev_type,
        pt,
        pt,
        button,
        buttons,
        QtCore.Qt.KeyboardModifier.NoModifier,
    )


class TestGeminiBatch10(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_qt()

    def setUp(self) -> None:
        self._tmp_ctx = TemporaryDirectory()
        self.addCleanup(retry_windows_lock, self._tmp_ctx.cleanup)
        self.tmp_root = Path(self._tmp_ctx.name).resolve()
        self.settings_file = self.tmp_root / "isolated_settings" / "settings.json"
        self.legacy_settings_file = self.tmp_root / "isolated_settings" / "legacy_settings.json"
        p1 = patch.object(lyric_files, "SETTINGS", self.settings_file)
        p2 = patch.object(lyric_files, "LEGACY_SETTINGS", self.legacy_settings_file)
        p1.start()
        p2.start()
        self.addCleanup(p2.stop)
        self.addCleanup(p1.stop)

    # ------------------------------------------------------------------ AD · 03 播放定位
    def test_ad_auto_next_pause_scrub_replay_and_late_tick_guard(self) -> None:
        """Fake-clock + mock-backend check: late tick after pause+scrub must not advance line or restart play."""
        wav_p = self.tmp_root / "ad_song.wav"
        wav_p.write_bytes(b"FAKE_PCM_SOURCE")

        wb = SyllableRibbonWorkbench(context=ws.ProjectContext(), shell=Mock())
        self.addCleanup(wb.deleteLater)
        self.addCleanup(wb.close)
        self.addCleanup(wb.cleanup)

        # 3 timed lines separated by interludes:
        # Line 0: [5.00, 6.00] -> auto_next bounds [4.92, 6.16], view [3.80, 7.20]
        # Line 1: [20.00, 21.00] -> auto_next bounds [19.92, 21.16], view [18.80, 22.20]
        # Line 2: [30.00, 31.00] -> auto_next bounds [29.92, 31.16]
        wb.doc = at.parse_lrc_document(
            "[00:05.00]空[00:05.50]へ[00:06.00]\n"
            "[00:20.00]星[00:20.50]が[00:21.00]\n"
            "[00:30.00]光[00:30.50]る[00:31.00]\n"
        )
        wb._refresh_line_list()
        wb.select_line(0)
        wb.ribbon.resize(900, 220)
        wb._play_timer.setInterval(60_000)  # Prevent spontaneous wall-clock ticks; ticks are driven explicitly.
        wb.audio_path = str(wav_p)
        wb.sw_auto_next.setChecked(True, animate=False)

        clock = [100.0]
        fake_pcm = np.zeros((35 * audio_player.SliceAuditionPlayer.SAMPLE_RATE, 2), dtype="<i2")
        silent_winsound = Mock(SND_FILENAME=1, SND_ASYNC=2, SND_PURGE=4)
        played_windows: list[tuple[float, float | None]] = []
        orig_play_window = wb._player.play_window

        def _tracked_play_window(path, start_sec, end_sec=None, speed=1.0):
            ok = orig_play_window(path, start_sec, end_sec, speed=speed)
            if ok:
                played_windows.append((round(float(start_sec), 3), None if end_sec is None else round(float(end_sec), 3)))
            return ok

        def _scrub_to(start_sec: float, end_sec: float) -> None:
            left = QtCore.Qt.MouseButton.LeftButton
            none = QtCore.Qt.MouseButton.NoButton
            p0 = QtCore.QPointF(wb.ribbon._sec_to_x(start_sec), 60.0)
            p1 = QtCore.QPointF(wb.ribbon._sec_to_x(end_sec), 60.0)
            wb.ribbon.mousePressEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonPress, p0, left, left))
            wb.ribbon.mouseMoveEvent(_mouse_event(QtCore.QEvent.Type.MouseMove, p1, none, left))
            wb.ribbon.mouseReleaseEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonRelease, p1, left, none))

        with (
            patch.object(audio_player, "winsound", silent_winsound),
            patch.object(audio_player.time, "perf_counter", side_effect=lambda: clock[0]),
            patch.object(audio_player.audio_tools, "decode_stereo_i16", return_value=fake_pcm),
            patch.object(wb._player, "_play_pcm_bytes", return_value=True),
            patch.object(wb._player, "play_window", side_effect=_tracked_play_window),
            patch.object(wb, "_next_playable_line_index", wraps=wb._next_playable_line_index) as auto_next_spy,
        ):
            # Phase 1: Start auto_next on line 0 (5.00..6.16), advance +0.40s -> 5.40s, then pause.
            wb.toggle_play_line()
            self.assertTrue(wb._play_timer.isActive())
            self.assertEqual(wb.current_line_idx, 0)
            self.assertEqual(played_windows, [(5.0, 6.16)])

            clock[0] = 100.40
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 0)
            self.assertAlmostEqual(wb.ribbon.playhead_sec, 5.40, places=2)
            self.assertEqual(auto_next_spy.call_count, 0)

            wb.toggle_play_line()  # Pause -> stop_play()
            self.assertFalse(wb._play_timer.isActive())
            self.assertFalse(wb._player.is_playing)

            # Phase 2: Scrub playhead after pause to 5.75s (must stay paused on line 0).
            _scrub_to(5.45, 5.75)
            dragged_sec_0 = wb.ribbon.playhead_sec
            self.assertEqual(wb.current_line_idx, 0)
            self.assertAlmostEqual(dragged_sec_0, 5.75, delta=0.02)
            self.assertFalse(wb._play_timer.isActive())
            self.assertEqual(auto_next_spy.call_count, 0)

            # Phase 3: Late old _on_play_tick() arrives after pause+scrub (clock past old line-0 end).
            # Reproduces defect in qt_ui/timing_editor.py:_on_play_tick when stop_play() leaves _play_mode='auto_next'.
            clock[0] = 102.0
            wb._on_play_tick()
            self.assertEqual(
                wb.current_line_idx,
                0,
                "Late playback tick after pause+scrub must not erroneously advance current line",
            )
            self.assertAlmostEqual(wb.ribbon.playhead_sec, dragged_sec_0, places=3)
            self.assertFalse(wb._play_timer.isActive())
            self.assertEqual(auto_next_spy.call_count, 0)
            self.assertEqual(len(played_windows), 1)

            # Phase 4: Replay from dragged position (5.75..6.16); natural end advances auto_next exactly once to line 1.
            wb.toggle_play_line()
            self.assertTrue(wb._play_timer.isActive())
            self.assertEqual(len(played_windows), 2)
            self.assertAlmostEqual(played_windows[-1][0], dragged_sec_0, places=2)
            self.assertAlmostEqual(played_windows[-1][1], 6.16, places=2)

            clock[0] = 102.25  # 5.75 + 0.25 = 6.00 < 6.16
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 0)
            self.assertAlmostEqual(wb.ribbon.playhead_sec, dragged_sec_0 + 0.25, places=2)
            self.assertEqual(auto_next_spy.call_count, 0)

            clock[0] = 102.60  # 5.75 + 0.60 = 6.35 >= 6.16 -> natural cycle end
            wb._on_play_tick()
            self.assertEqual(auto_next_spy.call_count, 1)
            self.assertEqual(wb.current_line_idx, 1)
            self.assertAlmostEqual(wb.ribbon.playhead_sec, 19.92, places=2)
            self.assertTrue(wb._play_timer.isActive())
            self.assertEqual(len(played_windows), 3)
            self.assertEqual(played_windows[-1], (19.92, 21.16))

            # Phase 5: Pause on line 1, scrub to 20.40s, and deliver another late tick past line 1 end.
            wb.toggle_play_line()
            self.assertFalse(wb._play_timer.isActive())
            _scrub_to(20.00, 20.40)
            dragged_sec_1 = wb.ribbon.playhead_sec
            self.assertAlmostEqual(dragged_sec_1, 20.40, delta=0.02)

            clock[0] = 106.0
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 1)
            self.assertAlmostEqual(wb.ribbon.playhead_sec, dragged_sec_1, places=3)
            self.assertFalse(wb._play_timer.isActive())
            self.assertEqual(auto_next_spy.call_count, 1)
            self.assertEqual(len(played_windows), 3)

            # A failed next window must stop here, not skip to line 2 on the next tick.
            wb.select_line(0)
            wb.toggle_play_line()
            clock[0] += 2
            with patch.object(wb._player, "play_window", return_value=False) as failed:
                wb._on_play_tick()
                wb._on_play_tick()
                self.assertEqual(wb.current_line_idx, 1)
                self.assertFalse(wb._play_timer.isActive())
                failed.assert_called_once()

            # A cancelled drag must not revive playback after selecting another line.
            wb.sw_continuous.setChecked(True, animate=False)
            wb.toggle_play_line()
            wb._on_seek(20.3)
            self.assertTrue(wb._resume_after_scrub)
            wb.select_line(0)
            wb._on_seek_finished(20.4)
            self.assertFalse(wb._play_timer.isActive())

            # EOF can arrive between a player query and a speed toggle.
            wb.toggle_play_line()
            clock[0] += 36
            self.assertFalse(wb._player.is_playing)
            count = len(played_windows)
            wb.speed_combo.setCurrentIndex(wb.speed_combo.findData(0.75))
            self.assertFalse(wb._play_timer.isActive())
            self.assertAlmostEqual(wb.ribbon.playhead_sec, 35.0)
            self.assertEqual(len(played_windows), count)

    # ------------------------------------------------------------------ AE · 08 三版交付的音轨身份
    def test_ae_delivery_off_chorus_same_basename_and_song_switch_isolation(self) -> None:
        """Only off+chorus checked, identical filename in distinct dirs, and song-switch result isolation."""
        song_a = self.tmp_root / "song_a"
        song_b = self.tmp_root / "song_b"
        a_on = song_a / "on" / "vocal.wav"
        a_off = song_a / "off" / "mix.wav"
        a_chorus = song_a / "chorus" / "mix.wav"
        a_vid = song_a / "bg.mp4"
        a_exp = song_a / "exports"
        a_out = a_exp / "karaoke"

        b_on = song_b / "on" / "vocal.wav"
        b_off = song_b / "off" / "mix.wav"
        b_chorus = song_b / "chorus" / "mix.wav"
        b_exp = song_b / "exports"
        b_out = b_exp / "karaoke"

        for p, data in (
            (a_on, b"A_ON"),
            (a_off, b"A_OFF"),
            (a_chorus, b"A_CHORUS"),
            (a_vid, b"A_VID"),
            (a_out / "On Vocal.mkv", b"A_OUT_ON"),
            (a_out / "Off Vocal.mkv", b"A_OUT_OFF"),
            (a_out / "Backing Vocals.mkv", b"A_OUT_CHORUS"),
            (b_on, b"B_ON"),
            (b_off, b"B_OFF"),
            (b_chorus, b"B_CHORUS"),
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        a_proj = song_a / ws.PROJECT_FILENAME
        a_proj.write_text(
            json.dumps(
                {
                    "schema": ws.SCHEMA_VERSION,
                    "song_title": "Song A",
                    "source_audio": str(a_on),
                    "instrumental_audio": str(a_off),
                    "chorus_audio": str(a_chorus),
                    "export_dir": str(a_exp),
                    "exports": {},
                    "extras": {"karaoke_video": {"path": str(a_vid), "source": ""}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        b_proj = song_b / ws.PROJECT_FILENAME
        b_proj.write_text(
            json.dumps(
                {
                    "schema": ws.SCHEMA_VERSION,
                    "song_title": "Song B",
                    "source_audio": str(b_on),
                    "instrumental_audio": str(b_off),
                    "chorus_audio": str(b_chorus),
                    "export_dir": str(b_exp),
                    "exports": {},
                    "extras": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        captured_audits: list[tuple[dict[str, Path], dict[str, str], dict]] = []
        orig_inspect = delivery_audit.inspect_versions

        def _spy_inspect(outputs, masters, **kwargs):
            report = orig_inspect(outputs, masters, **kwargs)
            captured_audits.append((dict(outputs), dict(masters), report))
            return report

        class _SyncReport:
            def __init__(self, _parent, _title, work, *, cancel=None) -> None:
                self._work = work
                self._cancel = cancel

            def exec(self) -> int:
                self._work(lambda _msg: None)
                return 0

        with (
            patch.object(nle_launcher, "available_tools", return_value=[]),
            patch.object(workflow_tools, "Report", _SyncReport),
            patch.object(delivery_audit, "_resolve_ffmpeg", return_value=None),
            patch.object(delivery_audit, "inspect_versions", side_effect=_spy_inspect),
        ):
            ctx = ws.ProjectContext()
            ctx.open_project(a_proj)
            shell = Mock()
            deliv = Delivery(ctx, shell)
            self.addCleanup(deliv.deleteLater)
            self.addCleanup(deliv.close)

            # Part 1: Song A — check ONLY off + chorus (same filename mix.wav in different folders).
            deliv.mode.setCurrentIndex(0)  # MKV
            deliv.switches["on"].setChecked(False, animate=False)
            self.assertFalse(deliv.switches["on"].isChecked())
            self.assertTrue(deliv.switches["off"].isChecked())
            self.assertTrue(deliv.switches["chorus"].isChecked())
            self.assertIn(str(a_off), deliv.version_summary.text())
            self.assertIn(str(a_chorus), deliv.version_summary.text())

            deliv.audit_versions()
            self.assertEqual(len(captured_audits), 1)
            a_files, a_masters, a_rep = captured_audits[-1]
            self.assertEqual(a_files, {"off": a_out / "Off Vocal.mkv", "chorus": a_out / "Backing Vocals.mkv"})
            self.assertEqual(a_masters, {"off": str(a_off), "chorus": str(a_chorus)})
            self.assertEqual(Path(a_masters["off"]).name, "mix.wav")
            self.assertEqual(Path(a_masters["chorus"]).name, "mix.wav")
            self.assertNotEqual(a_masters["off"], a_masters["chorus"])
            self.assertEqual(a_rep["requested_versions"], ["off", "chorus"])
            rows = workflow_tools.describe(a_rep)
            self.assertIn(str(a_off), rows[2])
            self.assertIn(str(a_chorus), rows[3])
            ctx.audio_sync = {"ref_path": Path(ctx.source_audio).as_posix(),
                              "target_path": (a_off.parent / ".." / a_off.parent.name / a_off.name).as_posix()}
            deliv.mode.setCurrentIndex(1)
            deliv.refresh_sync()
            self.assertTrue(deliv.sync.isEnabled())
            ctx.audio_sync = {}
            deliv.mode.setCurrentIndex(0)
            self.assertEqual(a_rep["versions"]["off"]["master_path"], str(a_off))
            self.assertEqual(a_rep["versions"]["chorus"]["master_path"], str(a_chorus))
            self.assertTrue(a_rep["versions"]["off"]["exists"])
            self.assertTrue(a_rep["versions"]["chorus"]["exists"])

            # Error prompt when delivered version keys do not match selected off+chorus set.
            deliv.expected_files = {"karaoke_off", "karaoke_chorus"}
            shell.toast.reset_mock()
            deliv.finish(
                {"karaoke_on": str(a_out / "On Vocal.mkv"), "karaoke_off": str(a_out / "Off Vocal.mkv")},
                "",
            )
            self.assertIn("实际输出与所选版本不符", deliv.message.text())
            self.assertEqual(ctx.exports, {})
            self.assertEqual(shell.toast.call_args.args[0], "交付已停止")
            self.assertEqual(shell.toast.call_args.kwargs.get("tone"), "error")

            # Part 2: Switch to undelivered Song B -> folder and full master paths switch cleanly, no Song A reuse.
            ctx.open_project(b_proj)
            deliv.refresh()
            self.assertEqual(Path(deliv.folder.path()), b_out)
            deliv.switches["on"].setChecked(False, animate=False)

            deliv.audit_versions()
            self.assertEqual(len(captured_audits), 2)
            b_files, b_masters, b_rep = captured_audits[-1]
            self.assertEqual(b_files, {"off": b_out / "Off Vocal.mkv", "chorus": b_out / "Backing Vocals.mkv"})
            self.assertEqual(b_masters, {"off": str(b_off), "chorus": str(b_chorus)})
            self.assertEqual(b_rep["status"], "fail")
            self.assertEqual(b_rep["requested_versions"], ["off", "chorus"])
            self.assertEqual(b_rep["versions"]["off"]["master_path"], str(b_off))
            self.assertEqual(b_rep["versions"]["chorus"]["master_path"], str(b_chorus))
            self.assertTrue(
                {("off", "missing_output"), ("chorus", "missing_output")}
                <= {(f["version"], f["code"]) for f in b_rep["findings"]}
            )

            # Part 3: Shortcut-mode (project_file is None) song switch while Song A delivery is in flight.
            # Reproduces defect in qt_ui/karaoke_studio.py:2093,2136-2140 where None == None writes Song A into Song B.
            ctx_sc = ws.ProjectContext()
            ctx_sc.update(
                source_audio=str(a_on),
                instrumental_audio=str(a_off),
                chorus_audio=str(a_chorus),
                extras={"karaoke_video": {"path": str(a_vid), "source": ""}, "delivery_dir": str(a_out)},
            )
            shell_sc = Mock()
            deliv_sc = Delivery(ctx_sc, shell_sc)
            self.addCleanup(deliv_sc.deleteLater)
            self.addCleanup(deliv_sc.close)
            deliv_sc.mode.setCurrentIndex(0)
            deliv_sc.sub_engine.setCurrentIndex(deliv_sc.sub_engine.findData("none"))
            deliv_sc.switches["on"].setChecked(False, animate=False)

            deferred_work: list = []
            deliver_calls: list[dict[str, str]] = []

            class _DeferredThread:
                def __init__(self, target=None, daemon=None) -> None:
                    self._target = target

                def start(self) -> None:
                    deferred_work.append(self._target)

            def _fake_deliver(_video, tracks, _folder, **_kwargs):
                _kwargs["progress"]("Song A progress")
                deliver_calls.append(dict(tracks))
                return {
                    "karaoke_off": str(a_out / "Off Vocal.mkv"),
                    "karaoke_chorus": str(a_out / "Backing Vocals.mkv"),
                }

            with (
                patch.object(karaoke_studio.threading, "Thread", _DeferredThread),
                patch.object(delivery, "deliver", side_effect=_fake_deliver),
            ):
                deliv_sc.start()
                self.assertEqual(len(deferred_work), 1)
                self.assertEqual(deliv_sc.expected_files, {"karaoke_off", "karaoke_chorus"})

                # User switches to Song B in shortcut mode before Song A's worker finishes.
                ctx_sc.update(
                    source_audio=str(b_on),
                    instrumental_audio=str(b_off),
                    chorus_audio=str(b_chorus),
                    exports={},
                )
                deliv_sc.refresh()
                self.assertNotEqual(Path(deliv_sc.folder.path()), a_out)
                shell_sc.toast.reset_mock()
                deliv_sc.sw_open_nle.setChecked(True, animate=False)

                # Song A worker finishes late; its outputs must NOT leak into Song B's exports or UI status.
                with patch.object(nle_launcher, "launch_tool") as launch:
                    deferred_work[0]()
                    launch.assert_not_called()
                shell_sc.toast.assert_not_called()
                self.assertTrue(deliv_sc.go.isEnabled())
                self.assertTrue(deliv_sc.audit.isEnabled())
                self.assertNotIn("Song A progress", deliv_sc.message.text())

            self.assertEqual(deliver_calls, [{"off": str(a_off), "chorus": str(a_chorus)}])
            self.assertEqual(
                ctx_sc.exports,
                {},
                "Late Song A delivery completion in shortcut mode must not pollute Song B ctx.exports",
            )
            self.assertNotIn("Off Vocal.mkv", deliv_sc.message.text())

            # A changed context may arrive before the view's refresh signal.
            ctx_sc.update(instrumental_audio=str(a_off))
            deliv_sc.audit_versions()
            self.assertEqual(len(captured_audits), 2)
            self.assertEqual(deliv_sc.inputs["off"], str(a_off))

    # ------------------------------------------------------------------ AF · 11 便携包重定位
    def test_af_relocated_portable_stale_tool_and_user_settings_fallback_readonly(self) -> None:
        """After moving extracted dir, explicit valid path wins, stale paths fall back or prompt, settings untouched."""
        old_bundle = self.tmp_root / "old_portable_dir"  # Intentionally absent (moved away)
        new_bundle = self.tmp_root / "relocated_portable_dir"
        explicit_dir = self.tmp_root / "explicit_valid_tools"

        explicit_pr = explicit_dir / "Adobe Premiere Pro.exe"
        new_pr = new_bundle / "tools" / "Adobe Premiere Pro.exe"
        new_link = new_bundle / "tools" / "Lin-K Lyrics.exe"
        new_song_dir = new_bundle / "songs" / "Track01"
        new_song_audio = new_song_dir / "song.wav"

        stale = str(old_bundle / "ffmpeg.exe")
        bundled = new_bundle / "ffmpeg.exe"
        bundled.parent.mkdir(parents=True, exist_ok=True)
        bundled.touch()
        # Restoring os.environ in place can drop empty Windows environment values.
        with (patch.object(os, "environ", dict(os.environ, IMAGEIO_FFMPEG_EXE=stale)),
              patch("imageio_ffmpeg._utils._get_ffmpeg_exe", return_value=str(bundled)),
              patch.object(ws.shutil, "which", return_value=None)):
            self.assertEqual(ws.resolve_ffmpeg(required=True), str(bundled))
            self.assertEqual(os.environ["IMAGEIO_FFMPEG_EXE"], stale)

        for p, data in (
            (explicit_pr, b"MZ_EXPLICIT_PR"),
            (new_pr, b"MZ_RELOCATED_PR"),
            (new_link, b"MZ_RELOCATED_LINK"),
            (new_song_audio, b"WAV_STUB"),
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        stale_link = old_bundle / "tools" / "Lin-K Lyrics.exe"
        stale_davinci = old_bundle / "tools" / "Resolve.exe"
        stale_proj_root = old_bundle / "projects"
        stale_audio_out = old_bundle / "audio_out"
        stale_lyrics_dir = old_bundle / "lyrics"
        stale_export_dir = old_bundle / "exports"
        stale_lexicon = old_bundle / "lexicon.json"
        stale_recent = old_bundle / "songs" / "OldSong" / ws.PROJECT_FILENAME

        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(
            json.dumps(
                {
                    "tool_paths": {
                        "premiere": str(explicit_pr),
                        "link_lyrics": str(stale_link),
                        "davinci": str(stale_davinci),
                    },
                    "app_settings": {
                        "default_project_root": str(stale_proj_root),
                        "default_audio_output_dir": str(stale_audio_out),
                        "default_lyrics_dir": str(stale_lyrics_dir),
                        "default_export_dir": str(stale_export_dir),
                        "default_lexicon_file": str(stale_lexicon),
                    },
                    "lyrics_folder": str(stale_lyrics_dir),
                    "recent_projects": [str(stale_recent)],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        orig_settings_bytes = self.settings_file.read_bytes()

        isolated_specs = tuple(
            ws.ToolSpec(s.key, s.label, s.exe_names, (), s.stage, s.download_url)
            for s in ws.TOOL_SPECS
        )

        def _fake_which(exe: str) -> str | None:
            if exe == "Adobe Premiere Pro.exe":
                return str(new_pr)
            if exe == "Lin-K Lyrics.exe":
                return str(new_link)
            return None

        with (
            patch.object(ws, "TOOL_SPECS", isolated_specs),
            patch.object(ws.shutil, "which", side_effect=_fake_which),
            patch.object(ws, "_lookup_app_path", return_value=""),
            patch.object(ws, "_scan_adobe_family", return_value=""),
            patch.object(ws, "find_store_nicokara", return_value=""),
            patch.object(ws, "_store_nicokara", return_value=""),
            patch.object(ws, "_detect_ffmpeg", return_value=""),
            patch.object(ort_backend, "available", return_value=["CPUExecutionProvider"]),
            patch.object(subprocess, "Popen", side_effect=AssertionError("Must never launch external software")),
        ):
            ctx = ws.ProjectContext()
            ctx.project_dir = new_song_dir
            env = ctx.environment(refresh=True)

            # 1. Explicit valid tool override takes priority over newly detected path in relocated dir.
            self.assertTrue(env["tools"]["premiere"]["found"])
            self.assertTrue(env["tools"]["premiere"]["overridden"])
            self.assertFalse(env["tools"]["link_lyrics"]["overridden"])
            self.assertEqual(ws.detect_environment({})["tools"]["premiere"]["path"], str(new_pr))
            self.assertEqual(env["tools"]["premiere"]["path"], str(explicit_pr))
            res_pr = nle_launcher.launch_tool("pr", ctx=ctx, dry_run=True)
            self.assertTrue(res_pr["ok"])
            self.assertEqual(res_pr["executable"], str(explicit_pr))

            # 2. Stale tool path from moved old dir must NOT shadow relocated bundle's valid tool.
            self.assertTrue(env["tools"]["link_lyrics"]["found"])
            self.assertEqual(env["tools"]["link_lyrics"]["path"], str(new_link))
            dialog = SettingsDialog(ctx)
            self.addCleanup(dialog.deleteLater)
            self.addCleanup(dialog.close)
            badge = dialog._tool_badges["link_lyrics"]
            self.assertEqual(badge.text(), "路径失效")
            self.assertIn(str(new_link), badge.toolTip())
            self.assertEqual(dialog._tool_fields["link_lyrics"].path(), str(stale_link))
            res_link = timing_bridge.launch_external_timer(
                "link",
                ctx=ctx,
                out_dir=str(self.tmp_root / "bridge_dry"),
                dry_run=True,
            )
            self.assertTrue(res_link["ok"])
            self.assertEqual(res_link["executable"], str(new_link))

            # 3. Stale tool path with no available fallback must surface clear needs_setup prompt.
            self.assertFalse(env["tools"]["davinci"]["found"])
            self.assertEqual(env["tools"]["davinci"]["path"], "")
            res_dv = nle_launcher.launch_tool("davinci", ctx=ctx, dry_run=True)
            self.assertFalse(res_dv["ok"])
            self.assertTrue(res_dv.get("needs_setup"))
            self.assertIn("未检测到", res_dv["error"])

            res_bad_explicit = nle_launcher.launch_tool("davinci", executable=stale_davinci, dry_run=True)
            self.assertFalse(res_bad_explicit["ok"])
            self.assertTrue(res_bad_explicit.get("needs_setup"))

            # 4. Stale user path settings from old_bundle must fall back to relocated valid directories.
            self.assertEqual(ctx.working_dir(), new_song_dir)
            self.assertEqual(lyric_files.picker_options(), {})
            self.assertEqual(ws.recent_projects(existing_only=True), [])
            self.assertEqual(singing._load_default_lexicon(), {})

            # Reproduces defect in workflow_state.py:176-205 where default_save_dir skips .is_dir() checks.
            self.assertEqual(ws.default_save_dir("project", ctx), new_song_dir.parent)
            self.assertEqual(ws.default_save_dir("audio", ctx, source_path=new_song_audio), new_song_audio.parent)
            self.assertEqual(ws.default_save_dir("lyrics", ctx), new_song_dir)
            self.assertEqual(ws.default_save_dir("export", ctx), new_song_dir / "exports")

        # 5. Probing and fallback must NEVER silently overwrite user settings.json.
        self.assertEqual(self.settings_file.read_bytes(), orig_settings_bytes)

        fresh = ws.ProjectContext()
        fresh.create_project(new_song_dir.parent / "Track02")
        self.assertEqual(Path(fresh.export_dir), fresh.project_dir / "exports")
        self.assertFalse(old_bundle.exists())


if __name__ == "__main__":
    unittest.main()
