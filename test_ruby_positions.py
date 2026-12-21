"""Regression tests for occurrence edits in timed and untimed lyrics."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import lyrics
import readings
import ruby_positions as positions


def group(text):
    return [w for w in positions.index_text(text)[1] if w.base=='恋']


def values(text):
    return [w.reading for w in group(text)]


def edit_second(text):
    words=positions.index_text(text)[1]
    return positions.render(text,words,{group(text)[1].key:'ido'})


class TestPositionEdits(unittest.TestCase):
    timed='[00:01:00]恋と[00:02:14]恋\n[00:03:03]恋と[00:04:04]恋'
    expected=['koi','ido','koi','koi']

    def test_native_ranges(self):
        draft=self.timed+'\n@Ruby1=恋,ko[00:00:16]i'
        result=edit_second(draft)
        self.assertEqual(values(result),self.expected)
        self.assertIn('恋,ido,[00:02:14],[00:03:03]',result)
        self.assertEqual(group(result)[2].raw,'ko[00:00:16]i')
        self.assertEqual(values(positions.strip_clock(result)),self.expected)
        self.assertNotIn(positions.LOCAL,result)

    def test_shared_clock_and_retime(self):
        for prefix in ('','[00:01.50]'):
            with self.subTest(prefix=prefix), TemporaryDirectory() as tmp:
                draft=prefix+'恋と恋\n恋と恋\n@Ruby1=恋,koi'
                result=edit_second(draft)
                target=Path(tmp)/'编辑稿.lrc'
                lyrics.save_copy(target,result,draft)
                raw=lyrics.read_text(target)[0]
                self.assertNotIn(positions.LOCAL,raw)
                self.assertEqual(values(positions.with_reference(target,raw)),self.expected)
                plain=Path(tmp)/'打轴.txt'
                lyrics.save_copy(plain,lyrics.pure_text(result),draft,draft,result)
                ref=str(plain)+'.reference.json'
                with self.assertRaises(ValueError):
                    positions.relink('別の歌',ref)
                retimed=positions.relink(self.timed,ref)
                self.assertNotIn(positions.LOCAL,retimed)
                self.assertEqual(values(retimed),self.expected)

    def test_variants_in_source(self):
        text='[kana:1こい1いど1こい1こい]\n'+self.timed
        for source in (text,lyrics.strip_time(text)):
            result,warnings=readings.annotate(source,'romaji')
            self.assertEqual(values(result),self.expected)
            queue=[w for w in positions.index_text(result,warnings)[1] if w.reason]
            self.assertEqual([w.reading for w in queue],self.expected)


if __name__=='__main__':
    unittest.main()
