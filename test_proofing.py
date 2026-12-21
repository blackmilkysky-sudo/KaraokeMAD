"""Deterministic tests. No internet, audio devices or user files required."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import model_kit
import proofing
import ruby_positions as rp
import singing


def _load_vocab() -> dict[str, int]:
    vocab_path = model_kit.FOLDER / model_kit.VOCAB
    if vocab_path.is_file():
        return json.loads(vocab_path.read_text('utf8'))
    chars = (
        ['[PAD]', '[UNK]', '|']
        + list(
            'ぁあぃいぅうぇえぉおかがきぎくぐけげこごさざしじすずせぜそぞ'
            'ただちぢっつづてでとどなにぬねのはばぱひびぴふぶぷへべぺほぼぽ'
            'まみむめもゃやゅゆょよらりるれろわをんゔー'
        )
    )
    return {ch: idx for idx, ch in enumerate(chars)}


def _synth_frame_log_probs(
    vocab: dict[str, int],
    segments: list[tuple[float, float, str, float]],
    total_sec: float,
    frame_sec: float = 0.02,
    secondary: list[tuple[float, float, str, float]] | None = None,
) -> singing.FrameLogProbs:
    """Build realistic normalized frame log-softmax probabilities for synthetic singing timelines."""
    n_frames = max(1, int(round(total_sec / frame_sec)))
    V = len(vocab)
    probs = np.full((n_frames, V), 1e-4, dtype=np.float64)
    probs[:, 0] = 0.92  # default blank

    for t0, t1, ch, p_main in segments:
        tid = vocab[ch]
        f0 = max(0, int(round(t0 / frame_sec)))
        f1 = min(n_frames, max(f0 + 1, int(round(t1 / frame_sec))))
        probs[f0:f1, :] = 1e-4
        probs[f0:f1, 0] = max(0.02, 1.0 - p_main - 0.05)
        probs[f0:f1, tid] = p_main

    for t0, t1, ch, p_alt in (secondary or ()):
        tid = vocab[ch]
        f0 = max(0, int(round(t0 / frame_sec)))
        f1 = min(n_frames, max(f0 + 1, int(round(t1 / frame_sec))))
        probs[f0:f1, tid] = np.maximum(probs[f0:f1, tid], p_alt)

    probs /= probs.sum(axis=1, keepdims=True)
    lp = np.log(probs).astype(np.float32)
    return singing.FrameLogProbs(lp, frame_sec, total_sec)


class ProofTests(unittest.TestCase):
    def test_name_scope(self):
        text = '空門蒼(CV.高森奈津美)\n門\n@Ruby1=空,そら\n@Ruby2=門,もん\n@Ruby3=蒼,あお'
        lines, words = rp.index_text(text)
        self.assertEqual(proofing.name_list(lines), ['空門蒼', '高森奈津美'])
        fake = {'query': {'search': [{'title': '作品', 'snippet': '空門蒼'}]}}
        with patch('proofing.get', side_effect=[json.dumps(fake), '空門 蒼（そらかど あお）']):
            items = proofing.check_names(['空門蒼'], lines, words, lambda *a: None)
        self.assertEqual([(i.key, i.kana) for i in items], [((1, 1, '門'), 'かど')])
        self.assertFalse(items[0].auto)
        with patch('proofing.get', side_effect=TimeoutError):
            items = proofing.check_names(['空門蒼'], lines, words, lambda *a: None)
        self.assertIn('查询失败', items[0].note)
        self.assertFalse(items[0].auto)

    def test_two_occurrences(self):
        for raw in ('[00:01.00]の[00:01.30]明日[00:02.00]と[00:02.30]明日[00:02.90]を', 'の明日と明日を'):
            lines, words = rp.index_text(raw + '\n@Ruby1=明日,あす')
            e = [
                (1.0, 'の', 0.99), (1.35, 'あ', 0.96), (1.5, 'す', 0.96), (2.0, 'と', 0.93),
                (2.4, 'あ', 0.94), (2.55, 'し', 0.96), (2.7, 'た', 0.97), (2.92, 'お', 0.99),
            ]
            out, times = singing.compare(lines, words, [e, e])
            self.assertEqual([(f.key, f.kana, f.auto) for f in out], [((1, 4, '明日'), 'あした', True)])
            self.assertEqual(len(times), 2)
            low = [(t, c, 0.2) for t, c, s in e]
            flags, _ = singing.compare(lines, words, [e, low])
            self.assertEqual(len(flags), 1)
            self.assertFalse(flags[0].auto)
            flags, _ = singing.compare(lines, words, [[], []])
            self.assertEqual(len(flags), 2)
            self.assertFalse(any(f.auto for f in flags))

    def test_dictionary_candidates_multisource(self):
        # Janome + expanded alternates cover multi-readings well beyond the legacy 19-word list
        t_wind, _ = singing.dictionary_candidates('風')
        self.assertTrue({'かぜ', 'ふう'}.issubset(t_wind))

        t_silver, e_silver = singing.dictionary_candidates('白銀')
        self.assertTrue({'しろがね', 'はくぎん'}.issubset(t_silver))
        self.assertNotIn('しらかね', t_silver)  # proper noun stays out of auto-trusted tier

        t_foam, _ = singing.dictionary_candidates('泡沫')
        self.assertTrue({'うたかた', 'ほうまつ'}.issubset(t_foam))

        # Okurigana-aware stem alignment: 行 + く -> い / ゆ
        t_go, _ = singing.dictionary_candidates('行', right_context='くよ')
        self.assertTrue({'い', 'ゆ'}.issubset(t_go))

        # Proper-noun / Kanwa-only readings stay in extended tier (never auto-trusted)
        t_one, e_one = singing.dictionary_candidates('一人')
        self.assertIn('ひとり', t_one)
        self.assertNotIn('かずと', t_one)
        self.assertIn('かずと', e_one)

        # User personal lexicon (both dict and reading_lexicon JSON entries) enters trusted tier
        extra_dict = singing._normalize_extra_lexicon({'夢見鳥': 'ゆめみどり'})
        t_custom, _ = singing.dictionary_candidates('夢見鳥', extra_lexicon=extra_dict)
        self.assertIn('ゆめみどり', t_custom)

        extra_entries = singing._normalize_extra_lexicon({
            'entries': [{'surface': '星屑', 'kana': 'ほしくず'}]
        })
        t_custom2, _ = singing.dictionary_candidates('星屑', extra_lexicon=extra_entries)
        self.assertIn('ほしくず', t_custom2)

    def test_ctc_log_prob_and_spoken_variants(self):
        vocab = _load_vocab()
        self.assertIn('きょー', singing.spoken_variants('きょう'))
        self.assertIn('ほんとー', singing.spoken_variants('ほんとう'))

        # Synthetic sung window for "の あー し たー お" (with sustained vowels 'ー')
        fp = _synth_frame_log_probs(
            vocab,
            [
                (0.10, 0.20, 'の', 0.90),
                (0.30, 0.42, 'あ', 0.88),
                (0.42, 0.54, 'ー', 0.85),
                (0.60, 0.72, 'し', 0.88),
                (0.78, 0.90, 'た', 0.88),
                (0.90, 1.00, 'ー', 0.85),
                (1.10, 1.20, 'お', 0.90),
            ],
            total_sec=1.40,
        )
        lp = fp.slice(0.0, 1.40)
        sc_ashita = singing.score_kana_window(lp, vocab, 'あした', 'の', 'お')
        sc_asu = singing.score_kana_window(lp, vocab, 'あす', 'の', 'お')
        self.assertGreater(sc_ashita - sc_asu, 15.0)

        # OpenJTalk long-vowel 'ー' handling: sung 'ほんとー' prefers 'ほんとう' over 'ほんと'
        fp_long = _synth_frame_log_probs(
            vocab,
            [
                (0.10, 0.22, 'ほ', 0.90),
                (0.24, 0.36, 'ん', 0.90),
                (0.40, 0.54, 'と', 0.90),
                (0.54, 0.86, 'ー', 0.92),
            ],
            total_sec=1.0,
        )
        lp_long = fp_long.slice(0.0, 1.0)
        sc_hontou = singing.score_kana_window(lp_long, vocab, 'ほんとう')
        sc_honto = singing.score_kana_window(lp_long, vocab, 'ほんと')
        self.assertGreater(sc_hontou, sc_honto)

    def test_ctc_scoring_recovers_garbled_greedy_and_respects_tiers(self):
        vocab = _load_vocab()
        # Lyric has 白銀 annotated as はくぎん, actually sung as しろがね,
        # while greedy decode is slightly garbled ('しらがね' on pass 1, 'しろかね' on pass 2).
        raw = '[00:00.20]の[00:00.40]白銀[00:01.30]を\n@Ruby1=白銀,はくぎん'
        lines, words = rp.index_text(raw)
        e1 = [
            (0.20, 'の', 0.96),
            (0.45, 'し', 0.90), (0.65, 'ら', 0.55), (0.88, 'が', 0.88), (1.08, 'ね', 0.90),
            (1.32, 'お', 0.96),
        ]
        e2 = [
            (0.20, 'の', 0.96),
            (0.45, 'し', 0.90), (0.65, 'ろ', 0.85), (0.88, 'か', 0.55), (1.08, 'ね', 0.90),
            (1.32, 'お', 0.96),
        ]
        # Without CTC probs, garbled greedy cannot auto-fix:
        legacy_out, _ = singing.compare(lines, words, [e1, e2])
        self.assertEqual(len(legacy_out), 1)
        self.assertFalse(legacy_out[0].auto)

        # With CTC frame probabilities where しろがね has strong acoustic mass (even with minor runner-up noise):
        fp = _synth_frame_log_probs(
            vocab,
            [
                (0.16, 0.26, 'の', 0.92),
                (0.40, 0.54, 'し', 0.86),
                (0.60, 0.74, 'ろ', 0.72),
                (0.82, 0.96, 'が', 0.74),
                (1.02, 1.16, 'ね', 0.86),
                (1.28, 1.38, 'お', 0.92),
            ],
            total_sec=1.60,
            secondary=[(0.60, 0.74, 'ら', 0.15), (0.82, 0.96, 'か', 0.15)],
        )
        out, _ = singing.compare(lines, words, [e1, e2], probs=[fp, fp], vocab=vocab)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].kana, 'しろがね')
        self.assertTrue(out[0].auto)
        self.assertIn('CTC', out[0].note)

    def test_ctc_scoring_extended_tier_and_okurigana_never_blindly_autofix(self):
        vocab = _load_vocab()
        # 1. Extended-only proper-noun reading (一人 -> かずと) suggests candidate with auto=False
        raw1 = '[00:00.20]の[00:00.40]一人[00:01.10]を\n@Ruby1=一人,ひとり'
        lines1, words1 = rp.index_text(raw1)
        ev1 = [
            (0.20, 'の', 0.95),
            (0.45, 'か', 0.90), (0.65, 'ず', 0.90), (0.85, 'と', 0.90),
            (1.12, 'お', 0.95),
        ]
        fp1 = _synth_frame_log_probs(
            vocab,
            [
                (0.16, 0.26, 'の', 0.92),
                (0.40, 0.54, 'か', 0.88),
                (0.60, 0.74, 'ず', 0.88),
                (0.80, 0.94, 'と', 0.88),
                (1.08, 1.18, 'お', 0.92),
            ],
            total_sec=1.40,
        )
        out1, _ = singing.compare(lines1, words1, [ev1, ev1], probs=[fp1, fp1], vocab=vocab)
        self.assertEqual(len(out1), 1)
        self.assertEqual(out1[0].kana, 'かずと')
        self.assertFalse(out1[0].auto)

        # 2. Okurigana stem (行く: annotated い, sung ゆ) -> surfaced as review suggestion (1-char stays auto=False)
        raw2 = '[00:00.20]を[00:00.45]行[00:00.80]く[00:01.10]よ\n@Ruby1=行,い'
        lines2, words2 = rp.index_text(raw2)
        ev2 = [(0.20, 'お', 0.95), (0.50, 'ゆ', 0.88), (0.82, 'く', 0.92), (1.12, 'よ', 0.95)]
        fp2 = _synth_frame_log_probs(
            vocab,
            [
                (0.16, 0.26, 'お', 0.92),
                (0.44, 0.68, 'ゆ', 0.88),
                (0.78, 0.94, 'く', 0.90),
                (1.08, 1.20, 'よ', 0.92),
            ],
            total_sec=1.40,
        )
        out2, _ = singing.compare(lines2, words2, [ev2, ev2], probs=[fp2, fp2], vocab=vocab)
        self.assertEqual(len(out2), 1)
        self.assertEqual(out2[0].kana, 'ゆ')
        self.assertFalse(out2[0].auto)

        # 3. Correct reading (風 = かぜ sung as かぜ) -> zero false alarms
        raw3 = '[00:00.20]の[00:00.40]風[00:00.90]を\n@Ruby1=風,かぜ'
        lines3, words3 = rp.index_text(raw3)
        ev3 = [(0.20, 'の', 0.95), (0.45, 'か', 0.92), (0.68, 'ぜ', 0.92), (0.92, 'お', 0.95)]
        fp3 = _synth_frame_log_probs(
            vocab,
            [
                (0.16, 0.26, 'の', 0.92),
                (0.40, 0.56, 'か', 0.90),
                (0.62, 0.78, 'ぜ', 0.90),
                (0.88, 0.98, 'お', 0.92),
            ],
            total_sec=1.20,
        )
        out3, _ = singing.compare(lines3, words3, [ev3, ev3], probs=[fp3, fp3], vocab=vocab)
        self.assertEqual(out3, [])

    def test_out_of_dict_ateji_still_flagged(self):
        vocab = _load_vocab()
        # Creative ateji not in any dictionary: 地球 annotated ちきゅう, sung as ふるさと
        raw = '[00:00.20]の[00:00.40]地球[00:01.30]を\n@Ruby1=地球,ちきゅう'
        lines, words = rp.index_text(raw)
        ev = [
            (0.20, 'の', 0.96),
            (0.45, 'ふ', 0.90), (0.65, 'る', 0.90), (0.85, 'さ', 0.90), (1.05, 'と', 0.90),
            (1.32, 'お', 0.96),
        ]
        fp = _synth_frame_log_probs(
            vocab,
            [
                (0.16, 0.26, 'の', 0.92),
                (0.40, 0.54, 'ふ', 0.88),
                (0.60, 0.74, 'る', 0.88),
                (0.80, 0.94, 'さ', 0.88),
                (1.00, 1.14, 'と', 0.88),
                (1.28, 1.38, 'お', 0.92),
            ],
            total_sec=1.60,
        )
        out, _ = singing.compare(lines, words, [ev, ev], probs=[fp, fp], vocab=vocab)
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0].auto)
        self.assertEqual(out[0].kana, 'ふるさと')

    def test_corrupted_download(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(model_kit, 'FOLDER', Path(tmp)):
            urls = ['https://primary.invalid/vocab', 'https://mirror.invalid/vocab']
            with patch.object(model_kit, 'candidate_urls', return_value=urls), \
                    patch.object(model_kit, 'urlopen', side_effect=lambda *_a, **_k: io.BytesIO(b'bad')) as fetch:
                with self.assertRaisesRegex(RuntimeError, '校验失败') as exc:
                    model_kit.install([model_kit.VOCAB], lambda *a: None)
                self.assertEqual([call.args[0].full_url for call in fetch.call_args_list], urls)
                self.assertEqual(str(exc.exception).count('校验失败'), 2)
            self.assertFalse(list(Path(tmp).iterdir()))


if __name__ == '__main__':
    unittest.main()
