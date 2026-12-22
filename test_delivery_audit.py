"""Read-only checks against short real streams using the bundled FFmpeg."""
from collections import Counter
from fractions import Fraction
from pathlib import Path
import json
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

import numpy as np

import delivery_audit as audit
import delivery


class DeliveryAuditTests(unittest.TestCase):
    def test_aac_fixed_delay_keeps_failure_and_recommends_pcm_check(self):
        for offset in (-21.34, 21.34):
            raw = dict(classification="fixed_offset", median_offset_ms=offset,
                       windows=[dict(reliable=True, center_sec=t, offset_ms=offset) for t in (8, 27)])
            for codec, fps, status, advise in (("aac", 60, "fail", True),
                                                ("aac", 24, "pass", False),
                                                ("pcm_s16le", 60, "fail", False)):
                summary, findings = audit._summarize_drift(
                    raw, frame_threshold_ms=1000 / fps, version_key="on", label="On", audio_codec=codec)
                self.assertEqual(summary["status"], status)
                self.assertEqual("无损混音" in summary["recommendation"], advise)
                if advise:
                    self.assertIn("偏晚" if offset < 0 else "偏早", findings[0]["message"])
                    self.assertEqual(findings[0]["code"], "audio_offset_exceeds_frame")

    def test_container_delay_replaces_obsolete_pcm_advice(self):
        raw = dict(classification="fixed_offset", median_offset_ms=25, recommendation="音轨偏早",
                   windows=[dict(reliable=True, offset_ms=25)])
        corrected = audit._apply_av_start_offset(raw, .025)
        self.assertNotIn("偏早", corrected["recommendation"])
        corrected = audit._apply_av_start_offset(raw, .050)
        self.assertIn("偏晚", corrected["recommendation"])
        self.assertNotIn("偏早", corrected["recommendation"])
        self.assertEqual(raw["windows"][0]["offset_ms"], 25)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def ffmpeg(self, *args):
        subprocess.run([delivery.get_ffmpeg_exe(), '-nostdin', '-v', 'error', *args], check=True,
                       cwd=self.root, creationflags=delivery.FLAGS)

    def test_missing_ffmpeg_still_reports_missing_master_per_version(self):
        video = self.root / "video.mp4"
        master = self.root / "master.wav"
        video.touch()
        master.touch()
        with patch.object(audit, "_resolve_ffmpeg", return_value=None):
            report = audit.inspect_versions(
                {"on": video, "off": video},
                {"on": master, "off": self.root / "absent.wav", "chorus": self.root},
            )
        self.assertEqual(report["status"], "fail")
        self.assertEqual({k: v["status"] for k, v in report["versions"].items()},
                         {"on": "review", "off": "fail", "chorus": "fail"})
        self.assertCountEqual([(f["version"], f["code"]) for f in report["findings"]],
                              [("all", "missing_ffmpeg"), ("off", "missing_master"),
                               ("chorus", "missing_output"), ("chorus", "missing_master")])

    def test_missing_corrupt_and_cancel(self):
        p = self.root/'bad.mp4'
        p.write_bytes(b'bad')
        result = audit.inspect_versions({'off': p}, {'on': p, 'off': p})
        self.assertEqual(result['status'], 'fail')
        self.assertIn('missing_output', [f['code'] for f in result['findings']])
        self.assertEqual(result['versions']['off']['status'], 'fail')
        with self.assertRaises(InterruptedError):
            audit.inspect_versions({'off': p}, {'off': p}, cancelled=lambda: True)

    def test_fractional_fps_remux_and_wrong_master(self):
        self.ffmpeg('-f','lavfi','-i','color=blue:s=160x90:r=24000/1001:d=16',
                    '-c:v','libx264','-preset','ultrafast','v.mp4')
        masters, files = {}, {}
        for k, ext, seed in [('on','mp4',10),('off','mkv',20)]:
            masters[k] = self.root/(k+'.wav')
            files[k] = self.root/(k+'.'+ext)
            self.ffmpeg('-f','lavfi','-i',f'anoisesrc=seed={seed}:duration=16:r=16000',
                        '-af','volume=0:enable=lt(t\\,1)',masters[k].name)
            self.ffmpeg('-i','v.mp4','-i',masters[k].name,'-c:v','copy','-c:a','aac',files[k].name)
        report = audit.inspect_versions(files, masters)
        json.dumps(report, allow_nan=False)
        self.assertEqual(report['status'], 'pass', report['findings'])
        for item in report['versions'].values():
            self.assertEqual(item['video']['fps'], '24000/1001')
            self.assertEqual(item['video']['decoded_frames'], 384)
        swapped = audit.inspect_versions(files, dict(on=masters['off'],off=masters['on']))
        self.assertEqual(swapped['status'], 'fail', swapped['findings'])
        self.assertIn('audio_wrong_master_match', [i['code'] for i in swapped['findings']])

    def test_silence_is_not_zero_offset(self):
        p = self.root/'silent.mkv'
        self.ffmpeg('-f','lavfi','-i','color=s=160x90:r=24:d=4','-f','lavfi','-i',
                    'anullsrc=r=16000:cl=mono:d=4','-c:v','libx264','-c:a','pcm_s16le',p.name)
        result = audit.inspect_versions({'on':p}, {'on':p})
        self.assertEqual(result['status'], 'review', result['findings'])
        self.assertFalse(result['versions']['on']['drift']['reliable_windows'])

    def _write_pcm_wav(self, name: str, samples: np.ndarray, sr: int = 16000) -> Path:
        path = self.root / name
        clipped = np.clip(samples, -0.98, 0.98)
        pcm = np.round(clipped * 32767.0).astype('<i2')
        with wave.open(str(path), 'wb') as wf:
            wf.setnchannels(pcm.shape[1] if pcm.ndim == 2 else 1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())
        return path

    def test_stereo_damage_can_hide_behind_a_matching_mono_mix(self):
        rng = np.random.default_rng(182)
        center, side = rng.normal(0, 0.1, (2, 12 * 16000))
        stereo = np.column_stack((center + side, center - side))
        master = self._write_pcm_wav('stereo.wav', stereo)
        mono = self._write_pcm_wav('center.wav', center)
        self.ffmpeg('-f', 'lavfi', '-i', 'color=s=160x90:r=24:d=12',
                    '-c:v', 'libx264', '-preset', 'ultrafast', 'v.mp4')

        def mux(name, audio):
            out = self.root / (name + '.mkv')
            self.ffmpeg('-i', 'v.mp4', '-i', audio.name, '-c', 'copy', out.name)
            return out

        normal = mux('stereo', master)
        self.assertEqual(audit.inspect_versions({'on': normal}, {'on': master})['status'], 'pass')
        for code, data in [('stereo_channels_reversed', stereo[:, ::-1]),
                           ('stereo_collapsed', np.column_stack((center, center))),
                           ('audio_channel_missing', np.column_stack((2 * center, center * 0)))]:
            with self.subTest(code=code):
                damaged = mux(code, self._write_pcm_wav(code + '.wav', data))
                result = audit.inspect_versions({'on': damaged}, {'on': master})
                self.assertEqual(result['versions']['on']['drift']['status'], 'pass')
                self.assertEqual(result['status'], 'review', result['findings'])
                self.assertIn(code, [f['code'] for f in result['findings']])

        # Mono duplication is normal when the input itself is mono.
        dual = mux('dual', self._write_pcm_wav('dual.wav', np.column_stack((center, center))))
        self.assertEqual(audit.inspect_versions({'on': dual}, {'on': mono})['status'], 'pass')

        # The same downmix does not make two stereo masters interchangeable.
        masters = {'on': master, 'off': self.root / 'stereo_channels_reversed.wav'}
        reused = mux('reused', master)
        report = audit.inspect_versions({'on': normal, 'off': reused}, masters)
        self.assertEqual(report['status'], 'fail')
        self.assertIn('duplicate_output_audio', [f['code'] for f in report['findings']])
        distinct = audit.inspect_versions(
            {'on': normal, 'off': self.root / 'stereo_channels_reversed.mkv'}, masters)
        self.assertNotIn('duplicate_output_audio', [f['code'] for f in distinct['findings']])

    def test_audible_tail_missing_even_if_audio_and_video_end_together(self):
        sr = 16000
        rng = np.random.default_rng(914)
        data = 0.12 * rng.standard_normal(12 * sr)
        master = self._write_pcm_wav('uncut.wav', data, sr=sr)
        padded = data.copy()
        padded[-sr // 2:] = 0.
        muted = self._write_pcm_wav('muted.wav', padded, sr=sr)
        for name, duration, wav in [('short', '11.5', master), ('padded', '12', muted)]:
            with self.subTest(name=name):
                out = self.root / (name + '.mkv')
                self.ffmpeg('-f', 'lavfi', '-i', 'color=s=160x90:r=24:d=12', '-i', wav.name,
                            '-t', duration, '-c:v', 'libx264', '-preset', 'ultrafast',
                            '-c:a', 'pcm_s16le', out.name)
                result = audit.inspect_versions({'on': out}, {'on': master})
                self.assertEqual(result['status'], 'review', result['findings'])
                self.assertEqual(result['versions']['on']['drift']['status'], 'pass')
                self.assertIn('audio_tail_missing', [f['code'] for f in result['findings']])
                # Trimming only existing silence must remain a clean match.
                control = audit.inspect_versions({'on': out}, {'on': muted})
                self.assertEqual(control['status'], 'pass', control['findings'])

    def test_av_joint_shift_keeps_sync_and_audio_only_delay_fails_with_sign(self):
        # Independent fixture: 12.0 s @ 60/1 fps (720 frames, 16.6667 ms/frame),
        # lossless 16 kHz mono aperiodic noise (no lossy encoder priming delay).
        sr = 16000
        dur_sec = 12
        rng = np.random.default_rng(101)
        master = self._write_pcm_wav('av_master.wav', 0.15 * rng.standard_normal(dur_sec * sr), sr=sr)

        self.ffmpeg(
            '-f', 'lavfi', '-i', f'color=blue:s=160x90:r=60:d={dur_sec}',
            '-c:v', 'libx264', '-preset', 'ultrafast', 'v60.mp4',
        )
        base_mkv = self.root / 'base_sync.mkv'
        shifted_both_mkv = self.root / 'shifted_both_100ms.mkv'
        delayed_audio_mkv = self.root / 'delayed_audio_100ms.mkv'

        self.ffmpeg('-i', 'v60.mp4', '-i', master.name, '-c:v', 'copy', '-c:a', 'copy', base_mkv.name)
        self.ffmpeg(
            '-copyts',
            '-itsoffset', '0.100', '-i', 'v60.mp4',
            '-itsoffset', '0.100', '-i', master.name,
            '-c:v', 'copy', '-c:a', 'copy',
            '-avoid_negative_ts', 'disabled',
            shifted_both_mkv.name,
        )
        self.ffmpeg(
            '-i', 'v60.mp4',
            '-itsoffset', '0.100', '-i', master.name,
            '-c:v', 'copy', '-c:a', 'copy',
            delayed_audio_mkv.name,
        )

        # Joint +100 ms shift on both A and V keeps relative sync (~0 ms) and normalized end_sec (12.0 s).
        joint = audit.inspect_versions(
            {'on': base_mkv, 'off': shifted_both_mkv},
            {'on': master, 'off': master},
        )
        self.assertEqual(joint['status'], 'pass', joint['findings'])
        self.assertEqual(
            joint['versions']['on']['video']['stream_sha256'],
            joint['versions']['off']['video']['stream_sha256'],
        )
        for key in ('on', 'off'):
            ver = joint['versions'][key]
            self.assertEqual(ver['video']['fps'], '60/1')
            self.assertEqual(ver['video']['decoded_frames'], 720)
            self.assertAlmostEqual(ver['video']['end_sec'], 12.0, delta=0.02)
            self.assertEqual(ver['drift']['status'], 'pass')
            self.assertGreaterEqual(ver['drift']['reliable_window_count'], 3)
            self.assertAlmostEqual(ver['drift']['median_offset_ms'], 0.0, delta=2.0)

        # Container-only +100 ms audio delay (identical PCM payload, audio lags video by 100 ms):
        # audio_drift sign convention requires negative offset (~ -100 ms), exceeding 1 frame (16.67 ms).
        delayed = audit.inspect_versions({'on': delayed_audio_mkv}, {'on': master})
        self.assertEqual(delayed['status'], 'fail', delayed['findings'])
        self.assertEqual(delayed['versions']['on']['status'], 'fail')
        self.assertIn('audio_offset_exceeds_frame', [f['code'] for f in delayed['findings']])
        drift = delayed['versions']['on']['drift']
        self.assertEqual(drift['status'], 'fail')
        self.assertGreaterEqual(drift['reliable_window_count'], 3)
        frame_ms = delayed['versions']['on']['video']['frame_duration_ms']
        self.assertAlmostEqual(frame_ms, 1000.0 / 60.0, delta=0.01)
        self.assertAlmostEqual(drift['median_offset_ms'], -100.0, delta=5.0)
        for win in drift['reliable_windows']:
            self.assertLess(win['offset_ms'], -frame_ms)
            self.assertAlmostEqual(win['offset_ms'], -100.0, delta=5.0)

        with patch.object(audit, '_probe_av_start_offset_sec', return_value=None):
            unknown = audit.inspect_versions({'on': delayed_audio_mkv}, {'on': master})
        self.assertEqual(unknown['status'], 'review')
        self.assertEqual(unknown['versions']['on']['drift']['status'], 'review')
        self.assertIn('av_start_unconfirmed', [f['code'] for f in unknown['findings']])

    def test_listening_hint_locates_difference_and_ignores_gain_only(self):
        sr = 8000
        rng = np.random.default_rng(435)
        first = rng.normal(0, 0.1, 75 * sr).astype('f')
        second = first * 0.5
        self.assertEqual(audit._listening_hint(first, second, sr), '')
        self.assertEqual(audit._listening_hint(first, np.zeros_like(first), sr), '')
        self.assertEqual(audit._listening_hint(first[:sr], second, sr), '')
        second[68*sr:72*sr] += rng.normal(0, 0.05, 4*sr)
        self.assertIn('01:08–01:12', audit._listening_hint(first, second, sr))

    def test_shared_accompaniment_swap_and_indistinguishable_masters(self):
        # Independent fixture: 12.0 s @ 24/1 fps (288 frames), lossless 16 kHz PCM.
        # Shared accompaniment A + independent vocal B:
        # - alpha=0.65 => theoretical correlation ~0.839 (> 0.75, catches old own_conf>=0.75 skip,
        #   yet gap 0.161 >= 0.10 clearly separates normal match vs swap).
        # - alpha=0.15 => theoretical correlation ~0.989 (gap 0.011 < 0.05, indistinguishable in windows).
        sr = 16000
        n = 12 * sr
        rng = np.random.default_rng(202)
        inst = 0.12 * rng.standard_normal(n)
        vocal_distinct = 0.12 * 0.65 * rng.standard_normal(n)
        vocal_faint = 0.12 * 0.15 * rng.standard_normal(n)

        off_wav = self._write_pcm_wav('shared_off.wav', inst, sr=sr)
        on_wav = self._write_pcm_wav('shared_on.wav', inst + vocal_distinct, sr=sr)
        chorus_wav = self._write_pcm_wav('shared_chorus.wav', inst + vocal_faint, sr=sr)

        self.ffmpeg(
            '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=24:d=12',
            '-c:v', 'libx264', '-preset', 'ultrafast', 'v24.mp4',
        )
        off_mkv = self.root / 'shared_off.mkv'
        on_mkv = self.root / 'shared_on.mkv'
        chorus_mkv = self.root / 'shared_chorus.mkv'
        for wav_p, mkv_p in ((off_wav, off_mkv), (on_wav, on_mkv), (chorus_wav, chorus_mkv)):
            self.ffmpeg('-i', 'v24.mp4', '-i', wav_p.name, '-c:v', 'copy', '-c:a', 'copy', mkv_p.name)

        # 1. Normal match control with clear vocal difference passes cleanly.
        normal = audit.inspect_versions({'on': on_mkv, 'off': off_mkv}, {'on': on_wav, 'off': off_wav})
        self.assertEqual(normal['status'], 'pass', normal['findings'])
        self.assertEqual(normal['findings'], [])
        self.assertEqual(normal['versions']['on']['status'], 'pass')
        self.assertEqual(normal['versions']['off']['status'], 'pass')

        # 2. Swapped outputs with shared accompaniment (own correlation > 0.75) must fail as wrong master.
        swapped = audit.inspect_versions({'on': off_mkv, 'off': on_mkv}, {'on': on_wav, 'off': off_wav})
        self.assertEqual(swapped['status'], 'fail', swapped['findings'])
        swapped_pairs = {(f['version'], f['code']) for f in swapped['findings']}
        self.assertIn(('on', 'audio_wrong_master_match'), swapped_pairs)
        self.assertIn(('off', 'audio_wrong_master_match'), swapped_pairs)
        for key in ('on', 'off'):
            self.assertEqual(swapped['versions'][key]['status'], 'fail')
            rel = swapped['versions'][key]['drift']['reliable_windows']
            self.assertGreaterEqual(len(rel), 3)
            mean_own_conf = sum(w['confidence'] for w in rel) / len(rel)
            self.assertGreater(mean_own_conf, 0.75)

        # 3. Near-identical masters (no distinguishable difference inside windows): never pass;
        # both aligned and swapped must demand human listening review while sync itself passes.
        for label, outs in (
            ('aligned', {'off': off_mkv, 'chorus': chorus_mkv}),
            ('swapped', {'off': chorus_mkv, 'chorus': off_mkv}),
        ):
            rep = audit.inspect_versions(outs, {'off': off_wav, 'chorus': chorus_wav})
            self.assertEqual(rep['status'], 'review', f'{label}: {rep["findings"]}')
            pairs = {(f['version'], f['code']) for f in rep['findings']}
            self.assertIn(('off', 'audio_master_ambiguous'), pairs, label)
            self.assertIn(('chorus', 'audio_master_ambiguous'), pairs, label)
            self.assertTrue(all('对照复听' in f['message'] for f in rep['findings']
                                if f['code'] == 'audio_master_ambiguous'))
            for key in ('off', 'chorus'):
                self.assertEqual(rep['versions'][key]['status'], 'review', label)
                self.assertEqual(rep['versions'][key]['drift']['status'], 'pass', label)

    def test_coarse_timebase_distinguishes_60_and_60000_over_1001(self):
        # 1. Direct coarse 1/1000 MKV timebase resolution: alternating 16/17 ms ticks must not
        # yield 1000/17 (~58.82 fps), and exact 60/1 must not be stolen by 60000/1001.
        self.assertEqual(
            audit._resolve_rational_fps(
                probe_tb=Fraction(1, 1000),
                packet_tb=Fraction(1, 1000),
                packet_durations=Counter({17: 160, 16: 80}),
                banner_fps=60.0,
                decoded_frames=240,
                video_end_sec=4.0,
            ),
            Fraction(60, 1),
        )
        self.assertEqual(
            audit._resolve_rational_fps(
                probe_tb=Fraction(1, 1000),
                packet_tb=Fraction(1, 1000),
                packet_durations=Counter({17: 164, 16: 76}),
                banner_fps=59.94,
                decoded_frames=240,
                video_end_sec=4.004,
            ),
            Fraction(60000, 1001),
        )
        self.assertEqual(
            audit._resolve_rational_fps(
                probe_tb=None,
                packet_tb=Fraction(1, 1000),
                packet_durations=Counter({17: 160, 16: 80}),
                banner_fps=None,
                decoded_frames=240,
                video_end_sec=4.0,
            ),
            Fraction(60, 1),
        )
        self.assertEqual(
            audit._resolve_rational_fps(
                probe_tb=None,
                packet_tb=Fraction(1, 1000),
                packet_durations=Counter({17: 164, 16: 76}),
                banner_fps=None,
                decoded_frames=240,
                video_end_sec=4.004,
            ),
            Fraction(60000, 1001),
        )
        self.assertEqual(
            audit._resolve_rational_fps(
                probe_tb=Fraction(1, 60),
                packet_tb=Fraction(1, 1000),
                packet_durations=Counter({17: 164, 16: 76}),
                banner_fps=59.94,
                decoded_frames=240,
                video_end_sec=4.004,
            ),
            Fraction(60000, 1001),
        )

        # 2. Short real MKV streams (240 frames = 4.000 s @ 60/1 vs 4.004 s @ 60000/1001).
        sr = 16000
        rng = np.random.default_rng(303)
        wav_60 = self._write_pcm_wav('fps60.wav', 0.15 * rng.standard_normal(4 * sr), sr=sr)
        wav_ntsc = self._write_pcm_wav('fps5994.wav', 0.15 * rng.standard_normal(64064), sr=sr)

        self.ffmpeg(
            '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=60',
            '-frames:v', '240', '-c:v', 'libx264', '-preset', 'ultrafast', 'v_int60.mkv',
        )
        self.ffmpeg(
            '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=60000/1001',
            '-frames:v', '240', '-c:v', 'libx264', '-preset', 'ultrafast', 'v_ntsc60.mkv',
        )
        mkv_60 = self.root / 'out_int60.mkv'
        mkv_ntsc = self.root / 'out_ntsc60.mkv'
        self.ffmpeg('-i', 'v_int60.mkv', '-i', wav_60.name, '-c:v', 'copy', '-c:a', 'copy', mkv_60.name)
        self.ffmpeg('-i', 'v_ntsc60.mkv', '-i', wav_ntsc.name, '-c:v', 'copy', '-c:a', 'copy', mkv_ntsc.name)

        rep_60 = audit.inspect_versions({'on': mkv_60}, {'on': wav_60})
        self.assertEqual(rep_60['status'], 'pass', rep_60['findings'])
        self.assertEqual(rep_60['versions']['on']['video']['fps'], '60/1')
        self.assertEqual(rep_60['versions']['on']['video']['decoded_frames'], 240)

        rep_ntsc = audit.inspect_versions({'on': mkv_ntsc}, {'on': wav_ntsc})
        self.assertEqual(rep_ntsc['status'], 'pass', rep_ntsc['findings'])
        self.assertEqual(rep_ntsc['versions']['on']['video']['fps'], '60000/1001')
        self.assertEqual(rep_ntsc['versions']['on']['video']['decoded_frames'], 240)

        mixed = audit.inspect_versions({'on': mkv_60, 'off': mkv_ntsc}, {'on': wav_60, 'off': wav_ntsc})
        self.assertEqual(mixed['status'], 'fail', mixed['findings'])
        self.assertIn('video_fps_mismatch', [f['code'] for f in mixed['findings']])
