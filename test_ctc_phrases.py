"""Japanese lyric alignment across rests and repeated passages."""
import unittest
from unittest.mock import patch

import auto_timing as at
import numpy as np


def events(word, times):
    return [(t, c, .9) for t, c in zip(times, word, strict=True)]


def draft(text, recognised, rests=(), name="lead_vocals.wav"):
    audio = np.full(16_000 * 16, .1, dtype=np.float32)
    for a, b in rests:
        audio[round(a*16000):round(b*16000)] = 0
    with patch.object(at.singing, "decode", return_value=audio), \
            patch.object(at.singing, "recognise", return_value=[recognised]):
        return at.auto_align_ctc(text, name)


class PhraseTimingTests(unittest.TestCase):
    phrase = "あいうえお"
    marked = "[00:06.00]あ[00:06.25]い[00:06.50]う[00:06.70]え[00:07.00]お[00:07.40]"

    def test_repeated_words_never_reuse_fixed_chorus_even_if_one_is_missing(self):
        text = "\n".join((self.phrase, self.marked, self.phrase))
        for before, after in [(1., 11.), (None, 11.), (1., None), (None, None)]:
            with self.subTest(before=before, after=after):
                heard = []
                for start in (before, 6., after):
                    if start is not None:
                        heard += events(self.phrase, [start + i*.2 for i in range(5)])
                doc = draft(text, heard)
                self.assertEqual([l.start_sec for l in doc.lines], [before, 6., after])
                self.assertEqual(at.render_lrc_document(doc).splitlines()[1], self.marked)

    def test_repeated_chorus_uses_relative_rhythm_with_local_bounds(self):
        clear = events(self.phrase, [1, 1.2, 1.5, 1.7, 2])
        weak = events("あなにぬお", [10, 10.02, 10.04, 10.06, 11.2])
        doc = draft(self.phrase + "\n" + self.phrase, clear + weak)
        ts = doc.lines[1].tokens
        self.assertEqual([t.start for t in ts], [10, 10.24, 10.6, 10.84, 11.2])
        self.assertIn("重复句", ts[0].boundary_hint)
        self.assertLess(ts[1].confidence, .5)

    def test_different_tempo_or_real_rest_does_not_copy_chorus(self):
        clear = events(self.phrase, [1, 1.2, 1.5, 1.7, 2])
        weak = events("あなにぬお", [10, 10.02, 10.04, 10.06, 12])
        text = self.phrase + "\n" + self.phrase
        ts = draft(text, clear + weak).lines[1].tokens
        self.assertEqual([t.start for t in ts], [10, 10.5, 11, 11.5, 12])
        self.assertNotIn("重复句", ts[0].boundary_hint)
        ts = draft(text, clear + weak, [(10.5, 11.6)]).lines[1].tokens
        self.assertEqual(ts[1].start, 10.02)

    def test_weak_prefix_moves_after_rest_but_exact_or_mixed_audio_stays(self):
        for head, name, expected in [('な', 'vocals.wav', 5), ('あ', 'vocals.wav', 1),
                                     ('な', 'mix.wav', 1)]:
            with self.subTest(head=head, name=name):
                heard = events(head + "いうえお", [1, 5.3, 5.6, 5.8, 6])
                doc = draft(self.phrase, heard, [(2, 5)], name)
                self.assertEqual(doc.lines[0].start_sec, expected)
                self.assertEqual(doc.lines[0].tokens[1].start, 5.3)

    def test_dense_run_between_good_matches_does_not_shift_following_words(self):
        heard = events("あなにぬおかき", [1, 1.02, 1.04, 1.06, 3, 3.3, 3.6])
        line = draft("あいうえおかき", heard).lines[0]
        self.assertEqual([t.start for t in line.tokens], [1, 1.5, 2, 2.5, 3, 3.3, 3.6])
        self.assertTrue(all(a.end == b.start for a,b in zip(line.tokens, line.tokens[1:])))

    def test_no_retiming_on_complete_user_lyrics(self):
        src = self.marked + "\n" + self.marked.replace("06.", "10.").replace("07.", "11.")
        self.assertEqual(at.render_lrc_document(draft(src, [])).strip(), src)

    def test_unrecognised_run_is_bounded_by_two_rests_and_next_phrase(self):
        line = lambda tokens: at.TimedLine(0, "", tokens)
        first = line([at.TimedToken(c, s, t, kana=c) for c, s, t in
                      zip(self.phrase, (2, 2.02, 2.1, 2.4, 2.6), (2.02, 2.1, 2.4, 2.6, 3))])
        second = line([at.TimedToken("か", 6, 6.4, kana="か")])
        rms = np.full(400, .1)
        rms[:50] = rms[250:300] = 0
        at._repair_vocal_phrases(at.TimedDocument([first, second]), rms, .01, [set(), {0}])
        self.assertEqual((first.start_sec, first.end_sec, second.start_sec), (1, 5, 6))
        self.assertTrue(all(t.confidence <= .4 for t in first.tokens))
