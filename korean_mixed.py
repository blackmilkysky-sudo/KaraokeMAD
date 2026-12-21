"""Conservative, offline Hangul → mixed-script lyric editing.

One Hanja per sung syllable. Decisions are per occurrence, never global
substitutions. Unknown words and unrecognised inflections stay untouched.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

import korean_lang as ko
import lyrics
import ruby_positions as rp


# The reading lexicon lists Korean spellings before alternate glyphs. Do not
# confuse simplified forms with distinct senses or invert single characters.
_CANONICAL = {}
for _han, _reading in ko.HANJA_WORDS.items():
    if len(_reading) >= 2 and len(_reading) == len(_han):
        _CANONICAL.setdefault(_reading, _han)

# Only these distinct senses go to the picker. A lone suggestion also needs
# confirmation if there is a common non-Sino-Korean reading (거리, 기대 etc.).
_CHOICES = {
    "사과": ("謝過", "沙果"), "은행": ("銀行", "銀杏"),
    "용기": ("勇氣", "容器"), "이상": ("理想", "以上", "異常"),
    "역사": ("歷史", "驛舍"), "가사": ("歌詞", "家事"),
    "기도": ("祈禱", "氣道"), "감사": ("感謝", "監査"),
    "감정": ("感情", "鑑定"), "기적": ("奇蹟", "汽笛"),
    "유성": ("流星", "有聲"), "전화": ("電話", "戰火"),
    "수도": ("首都", "水道", "修道"), "수상": ("受賞", "水上", "首相", "殊常"),
    "부정": ("否定", "不正", "不定", "父情"), "원망": ("怨望", "願望"),
    "사전": ("辭典", "事前", "事典"), "선물": ("禮物", "先物"),
    "결정": ("決定", "結晶"), "전차": ("電車", "戰車"),
    "무용": ("舞踊", "無用"), "영화": ("映畫", "榮華"),
    "동화": ("童話", "同化"), "천재": ("天才", "天災"),
}
_REVIEW = set("거리 기대 미련 공기 일기 주제가 시작 세기 여명 연분 영구 도로 부족 모과 사진 운동 미소".split())

# Display only. The UI stores the bare Hanja in itemData for editing.
MEANINGS = {
    "謝過": "道歉", "沙果": "苹果", "銀行": "银行", "銀杏": "银杏",
    "勇氣": "勇气", "容器": "容器", "理想": "理想", "以上": "以上", "異常": "异常",
    "歷史": "历史", "驛舍": "车站站房", "歌詞": "歌词", "家事": "家务",
    "祈禱": "祈祷", "氣道": "呼吸道", "感謝": "感谢", "監査": "审计",
    "感情": "情感", "鑑定": "鉴定", "奇蹟": "奇迹", "汽笛": "汽笛",
    "流星": "流星", "有聲": "有声", "電話": "电话", "戰火": "战火",
    "首都": "首都", "水道": "自来水管道", "修道": "修道", "受賞": "获奖",
    "水上": "水面上", "首相": "总理", "殊常": "可疑", "否定": "否定",
    "不正": "不正当", "不定": "不确定", "父情": "父爱", "怨望": "怨恨", "願望": "愿望",
    "辭典": "词典", "事前": "事先", "事典": "百科全书", "禮物": "礼物", "先物": "期货",
    "決定": "决定", "結晶": "结晶", "電車": "电车", "戰車": "坦克",
    "舞踊": "舞蹈", "無用": "无用", "映畫": "电影", "榮華": "荣华",
    "童話": "童话", "同化": "同化", "天才": "天才", "天災": "自然灾害",
    "距離": "距离", "期待": "期盼", "未來": "未来", "微笑": "微笑",
}

# Evidence is deliberately local: the immediately adjacent words and the
# grammatical ending. A tie or no supporting cue never selects the first entry.
# A slash marks this occurrence, so cues cannot leak across another verse.
_CUES = {
    "사과": {"謝過": r"미안\w* /|진심\w* /|/하|/한|/할|/했|/해|/드|/를 (?:드리|받아주|받아들|요구|해|하|했)",
           "沙果": r"(?:빨간|빨갛\w*|맛있는|달콤한|풋|익은) /|/(?:를|가|는)? (?:먹|깎|베어|씹|한입|주스|나무)"},
    "은행": {"銀行": r"(?:저축|금융|시중|중앙) /|/\w* (?:계좌|예금|대출|통장|송금|입금|적금|창구|돈을)",
           "銀杏": r"(?:노란|노랗\w*|구운) /|/\w* (?:나무|잎|열매|굽|구워|먹)"},
    "용기": {"勇氣": r"(?:작은|커다란|큰|새로운) /를 (?:내|줘)|/\w* (?:내어|내자|내라|내세|내고|냈|내봐|내서|내요|내$|줘|주세|주었|잃|얻|필요)",
           "容器": r"(?:플라스틱|유리|일회용|밀폐|빈) /|/에\w* (?:담|넣|붓)"},
    "이상": {"以上": r"(?:더|\w*[\d０-９]\w*) /", "異常": r"/(?:하|해|했|한|할|함|히|하게)|/이 (?:없|있|생)",
           "理想": r"(?:꿈과|높은) /|/을 (?:품|좇|꿈꾸|이루)"},
    "가사": {"歌詞": r"(?:노래\w*|곡의|음악\w*|이곡) /|/\w* (?:쓰|읽|외우|부르|적어)", "家事": r"/\w* (?:노동|분담|도우미)"},
    "역사": {"歷史": r"(?:세계|한국의|한국|우리의|인류\w*|오랜) /|/\w* (?:배우|공부|기록|교과서|흐름)",
           "驛舍": r"(?:철도|기차역|지하철) /|/\w* (?:대합실|승강장)"},
    "전화": {"電話": r"(?:휴대|휴대폰|부재중) /|/하|/했|/해|/\w* (?:걸|받|끊|울|왔|번호|통화)", "戰火": r"전쟁\w* /|/에 (?:휩싸|타버)"},
    "기도": {"祈禱": r"(?:간절한|간절히|신께|하늘에) /|/하|/해|/했|/\w* (?:드리|올리)", "氣道": r"/\w* (?:막|열어|확보|폐쇄)"},
    "기적": {"奇蹟": r"/\w* (?:일어|이루|믿|바라|꿈꾸)|작은 /", "汽笛": r"(?:기차\w*|열차\w*|뱃) /|/\w* (?:소리|울리)"},
    "감사": {"感謝": r"/(?:합니다|해요|드|한|하며|하네)|/를 (?:드|전)|진심으로 /", "監査": r"(?:회계|세무|국정) /|/\w* (?:실시|받|보고서)"},
    "수도": {"首都": r"(?:한국의|대한민국의|나라의|일본의) /|/는 서울", "水道": r"/\w* (?:요금|배관|꼭지|공사)"},
    "선물": {"禮物": r"(?:생일|크리스마스|졸업) /|/\w* (?:주|줘|받|준|보내|포장)", "先物": r"/\w* (?:거래|시장|투자)"},
    "유성": {"流星": r"(?:하늘\w*|밤하늘\w*) /|/\w* (?:떨어|쏟아|지나|빛나)", "有聲": r"/\w* (?:영화|음)"},
    "미소": {"微笑": r"/\w* (?:짓|지어|띠|보여|머금)|(?:환한|밝은|작은) /"},
    "시작": {"始作": r"/(?:하|한|해|할|했|되|된|될|됐|돼)|/을 (?:알리|해)"},
    "기대": {"期待": r"/(?:하|한|해|할|했|되|된|될|됐|돼)|/를 (?:걸|품)"},
    "영화": {"映畫": r"/\w* (?:보러|보았|봤|관람|찍|상영|감독)|(?:공포|멜로|액션) /", "榮華": r"부귀 /"},
    "감정": {"感情": r"/\w* (?:느끼|표현|숨기|상하)|(?:복잡한|슬픈) /", "鑑定": r"(?:보석|미술품|골동품) /"},
    "결정": {"決定": r"/(?:하|했|해|할|한|되|됐)|/을 (?:내리|내렸)", "結晶": r"(?:얼음|소금|눈의) /"},
    "거리": {"距離": r"(?:사이의|우리의|둘의) /|/를 (?:좁|재|두|벌)"},
}
# Exact suffixes, not a blind prefix search: 음악적, 기억하다 and 기억들에
# are distinct from arbitrary longer words beginning with those syllables.
_END = re.compile(
    r"(?:들)?(?:님)?(?:[이을를가은는도의만와과로에야아엔랑든]|이랑|이나|으로|로서|으로서|로써|으로써|에게|한테|께|께서|"
    r"에서|에게서|한테서|부터|까지|처럼|보다|마다|조차|마저|밖에|이라도|라도|뿐|속|중|적인|적|적으로|스럽게|스러운|히|롭게|로운|"
    r"이야|이여|이네|이란|이냐|이자|이든|이다|이지만|이라|이라고|라고|이고|이면|인|일|인가|인데|입니다|이었다|이었어|였어|예요|이에요)?"
    r"(?:도|만|은|는|를|이|의|조차|까지|부터|만은|만을|라도)?"
)
_VERB = re.compile(r"(?:하|해|했|한|할|함|합|되|된|될|됨|됐|돼)(?:다|고|며|면|는|던|던가|지|지만|지도|잖아|자|자고|자마자|기|길|기로|기를|기에|려|려는|려고|네|니|게|도록|니까|는지|나|어|어요|요|줘|줘요|봐|봐요|야|라|고서|고도|고싶어|겠어|겠다|세요|면서|습니다|니다|잖아요|었어|었지|어도|어야|때|수|까|까지|래|래요|게요|텐데|테니|거야|께|다면|면돼|도|서|버린|버려|지마|지못한|지않아|지요|죠)?")
_POLITE = re.compile(r"드(?:리(?:다|고|며|는|지|겠습니다|려고)?|려(?:요|서|도)?|립니다|린다|릴게요|렸(?:다|어|어요|습니다))")
_TOKEN = re.compile(r"(?<![\w@#])([가-힣]{2,})(?!\w)")
_TAGS = re.compile(f"(?:{lyrics.TAG.pattern})|(?:{lyrics.WORD_TAG.pattern})")
_SKIP = re.compile(r"\[[^\]]*]|<[^>]*>|\{[^}]*}|(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+")
_MAX = max(map(len, _CANONICAL))


@dataclass(frozen=True)
class Occurrence:
    row: int
    offset: int
    word: str
    stem: str
    options: tuple[str, ...]
    chosen: str = ""
    context: str = ""

    def label(self, han: str) -> str:
        form = han + self.word[len(self.stem):]
        meaning = MEANINGS.get(han)
        return f"{form} · {meaning}" if meaning else form

    @property
    def key(self):
        return self.row, self.offset, self.word


def is_noun_ending(tail: str) -> bool:
    """Recognized noun particles/inflections, including the empty ending."""
    return bool(_END.fullmatch(tail))


def _context(body, start, end, suffix):
    left = re.search(r"(\w+)\s+$", body[:start])
    right = re.match(r"\s+(\w+)", body[end:])
    before = ko.hanja_to_hangul_text(left[1]) if left else ""
    after = ko.hanja_to_hangul_text(right[1]) if right else ""
    return f"{before} /{suffix} {after}".rstrip()


def _matches(body, row, protected):
    masked = [m.span() for m in _SKIP.finditer(body)]
    for m in _TOKEN.finditer(body):
        start, end = m.span()
        if any(a < end and start < b for a, b in protected + masked):
            continue
        word = m[0]
        for n in range(min(len(word), _MAX), 1, -1):
            stem, ending = word[:n], word[n:]
            if stem not in _CANONICAL:
                continue
            polite = stem in {"사과", "감사"} and _POLITE.fullmatch(ending)
            if not (polite or is_noun_ending(ending) or _VERB.fullmatch(ending)):
                continue
            options = _CHOICES.get(stem, (_CANONICAL[stem],))
            context = _context(body, start, end, ending)
            # Vocative endings can mark a person's name, even on common nouns.
            if ending in {"야", "아"}:
                chosen = ""
            elif stem in _CHOICES or stem in _REVIEW:
                votes = [h for h, cue in _CUES.get(stem, {}).items() if h in options and re.search(cue, context)]
                chosen = votes[0] if len(votes) == 1 else ""
            else:
                chosen = options[0]
            yield Occurrence(row, start, word, stem, options, chosen, context)
            break


def inspect_lyrics(text: str) -> list[Occurrence]:
    """Use the same 1-based source rows and plain offsets as the Qt review canvas."""
    protected = {}
    if "@ruby" in text.lower() or rp.LOCAL in text:
        _, words = rp.index_text(text)
        for w in words:
            if w.raw or w.local:
                protected.setdefault(w.row, []).append((w.offset, w.offset + len(w.base)))
    items = []
    for i, raw in enumerate(text.splitlines(), 1):
        body = lyrics.plain(raw)
        visible = body.lstrip("\ufeff \t")
        if not visible or visible.startswith(("@", "#", "//")) or lyrics.classify(visible):
            continue
        items.extend(_matches(body, i, protected.get(i, [])))
    return items


def _apply(text: str, replacements: dict[tuple, str]) -> str:
    """Replace only source syllables, even inside word-timed LRC, KRC or YRC."""
    lines = text.splitlines(keepends=True)
    by_row = {}
    for (row, off, word), han in replacements.items():
        by_row.setdefault(row, []).append((off, word, han))
    for row, edits in by_row.items():
        line = lines[row-1]
        chars = list(line)
        positions = []
        cursor = 0
        for tag in _TAGS.finditer(line):
            positions.extend(range(cursor, tag.start()))
            cursor = tag.end()
        positions.extend(range(cursor, len(line)))
        for off, word, han in edits:
            assert "".join(line[i] for i in positions[off:off+len(word)]) == word
            for pos, ch in zip(positions[off:off+len(han)], han):
                chars[pos] = ch
        lines[row-1] = "".join(chars)
    return "".join(lines)


def convert_lyrics(text: str) -> tuple[str, int, list[Occurrence]]:
    """Return the editable draft, count of converted words, and unresolved occurrences."""
    items = inspect_lyrics(text)
    replacements = {item.key: item.chosen for item in items if item.chosen}
    return _apply(text, replacements), len(replacements), [item for item in items if not item.chosen]


def choose(text: str, item: Occurrence, han: str) -> str:
    if item not in inspect_lyrics(text) or item.chosen or han not in item.options:
        raise ValueError("歌词或候选已变化，请重新转换并核对。")
    return _apply(text, {item.key: han})
