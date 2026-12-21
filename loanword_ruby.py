"""Offline, opt-in source spellings for katakana and Hangul loanwords.

These are familiar written forms for singers, not a claim about the language
through which a word entered Japanese or Korean (e.g. コーヒー → coffee).
A Latin gloss occupies the ruby tier, never the sung/romanized reading.
"""
from __future__ import annotations

import unicodedata

import regex as re

import korean_mixed
import lyrics
import ruby_positions as rp


# source spelling | Japanese variants | Korean variants. A blank field means
# we do not offer an automatic choice (e.g. 기타 could also mean 其他).
_WORDS = """
coffee|コーヒー|커피
melody|メロディー メロディ|멜로디
music|ミュージック|뮤직
rhythm|リズム|리듬
harmony|ハーモニー|하모니
symphony|シンフォニー|심포니
piano|ピアノ|피아노
guitar|ギター|
violin|バイオリン ヴァイオリン|바이올린
cello|チェロ|첼로
saxophone|サクソフォン サックス|색소폰
trumpet|トランペット|트럼펫
flute|フルート|플루트
orchestra|オーケストラ|오케스트라
concert|コンサート|콘서트
album|アルバム|앨범
chorus|コーラス|코러스
vocal|ボーカル ヴォーカル|보컬
tempo|テンポ|템포
jazz|ジャズ|재즈
ballad|バラード|발라드
dance|ダンス|댄스
stage|ステージ|스테이지
studio|スタジオ|스튜디오
microphone|マイクロフォン マイク|마이크
radio|ラジオ|라디오
song|ソング|
love|ラブ ラヴ|러브
love song|ラブソング ラヴソング|러브송
love letter|ラブレター|러브레터
heart|ハート|하트
baby|ベイビー ベビー|베이비
darling|ダーリン|달링
kiss|キス|키스
smile|スマイル|스마일
honey|ハニー|허니
sweet|スイート スウィート|
happy|ハッピー|해피
birthday|バースデー バースデイ|버스데이
happy birthday|ハッピーバースデー ハッピーバースデイ|
party|パーティー パーティ|파티
goodbye|グッバイ|굿바이
hello|ハロー|헬로 헬로우
bye-bye|バイバイ|바이바이
thank you|サンキュー|땡큐
friend|フレンド|프렌드
boy|ボーイ|
girl|ガール|
boyfriend|ボーイフレンド|보이프렌드
girlfriend|ガールフレンド|걸프렌드
hero|ヒーロー|히어로
heroine|ヒロイン|히로인
idol|アイドル|아이돌
angel|エンジェル|엔젤
princess|プリンセス|프린세스
dream|ドリーム|
story|ストーリー|스토리
memory|メモリー メモリ|메모리
message|メッセージ|메시지 메세지
secret|シークレット|시크릿
miracle|ミラクル|미라클
magic|マジック|매직
fantasy|ファンタジー|판타지
romance|ロマンス|로맨스
romantic|ロマンチック|로맨틱
drama|ドラマ|드라마
movie|ムービー|무비
film|フィルム|필름
scene|シーン|
ending|エンディング|엔딩
opening|オープニング|오프닝
title|タイトル|타이틀
prologue|プロローグ|프롤로그
epilogue|エピローグ|에필로그
time|タイム|타임
world|ワールド|월드
star|スター|스타
superstar|スーパースター|슈퍼스타
moonlight|ムーンライト|문라이트
sunshine|サンシャイン|선샤인
sunset|サンセット|선셋
rainbow|レインボー|레인보우
blue|ブルー|블루
pink|ピンク|핑크
white|ホワイト|화이트
black|ブラック|블랙
orange|オレンジ|오렌지
color|カラー|컬러
diamond|ダイヤモンド ダイアモンド|다이아몬드
crystal|クリスタル|크리스털 크리스탈
glass|ガラス|
coffee shop|コーヒーショップ|커피숍
iced coffee|アイスコーヒー|아이스커피
milk tea|ミルクティー|밀크티
café au lait|カフェオレ|
kilo|キロ|킬로
pop|ポップ|
beat|ビート|비트
note|ノート|노트
sound|サウンド|사운드
playlist|プレイリスト|플레이리스트
karaoke||카라오케
mirror|ミラー|미러
sky|スカイ|스카이
summer|サマー|서머 썸머
winter|ウィンター ウインター|윈터
Christmas|クリスマス|크리스마스
Valentine|バレンタイン|밸런타인 발렌타인
Halloween|ハロウィン ハロウィーン|핼러윈 할로윈
calendar|カレンダー|캘린더
weekend|ウィークエンド|위켄드
chocolate|チョコレート チョコ|초콜릿 초콜렛
ice cream|アイスクリーム|아이스크림
cake|ケーキ|케이크
lemon|レモン|레몬
juice|ジュース|주스
milk|ミルク|밀크
cola|コーラ|콜라
café|カフェ|카페
latte|ラテ|라테 라떼
espresso|エスプレッソ|에스프레소
restaurant|レストラン|레스토랑
sandwich|サンドイッチ|샌드위치
pizza|ピザ|피자
hamburger|ハンバーガー|햄버거
pasta|パスタ|파스타
banana|バナナ|바나나
butter|バター|버터
cookie|クッキー|쿠키
candy|キャンディー キャンディ|캔디
caramel|キャラメル|캐러멜 카라멜
vanilla|バニラ|바닐라
camera|カメラ|카메라
photo|フォト|포토
video|ビデオ|비디오
television|テレビ テレビジョン|텔레비전 티비
computer|コンピューター コンピュータ|컴퓨터
smartphone|スマートフォン スマホ|스마트폰
internet|インターネット|인터넷
email|メール|이메일
telephone|テレフォン テレホン|텔레폰
earphone|イヤホン イヤフォン|이어폰
headphones|ヘッドフォン ヘッドホン|헤드폰
speaker|スピーカー|스피커
screen|スクリーン|스크린
game|ゲーム|게임
clear|クリア クリヤ|
level|レベル|레벨
robot|ロボット|로봇
digital|デジタル|디지털
data|データ|데이터
password|パスワード|패스워드
signal|シグナル|시그널
button|ボタン|버튼
switch|スイッチ|스위치
ticket|チケット|티켓
taxi|タクシー|택시
hotel|ホテル|호텔
elevator|エレベーター|엘리베이터
apartment|アパート|아파트
platform|プラットフォーム|플랫폼
park|パーク|파크
city|シティ シティー|시티
drive|ドライブ|드라이브
motorcycle|モーターサイクル|모터사이클
rocket|ロケット|로켓
airplane|エアプレーン|
parade|パレード|퍼레이드
festival|フェスティバル|페스티벌
fireworks|ファイアワークス|
dress|ドレス|드레스
shirt|シャツ|셔츠
T-shirt|ティーシャツ|티셔츠
skirt|スカート|스커트
jacket|ジャケット|재킷 자켓
ribbon|リボン|리본
sneakers|スニーカー|스니커즈
lipstick|リップスティック|립스틱
perfume|パフューム|퍼퓸
style|スタイル|스타일
fashion|ファッション|패션
design|デザイン|디자인
present|プレゼント|프레젠트
chance|チャンス|찬스
start|スタート|스타트
goal|ゴール|
game over|ゲームオーバー|
puzzle|パズル|퍼즐
"""

_JA, _KO = {}, {}
for _line in _WORDS.strip().splitlines():
    _source, _ja, _ko = _line.split("|")
    _JA.update(dict.fromkeys(_ja.split(), _source))
    _KO.update(dict.fromkeys(_ko.split(), _source))

_KATA = re.compile(r"[ァ-ヺーｦ-ﾟ]+")
_HANGUL = re.compile(r"[가-힣]+")
_MAX_KO = max(map(len, _KO))
_MASK = re.compile(r"\[[^\]]*]|<[^>]*>|\{[^}]*}|(?:https?://|www\.|[@#])\S+|[\w.+-]+@[\w.-]+", re.I)
_LATIN = re.compile(r"\p{Latin}[\p{Latin}\p{M} '’.-]*")


def is_gloss(base: str, label: str) -> bool:
    """Recognize ordinary @Ruby after a round trip, including manual edits."""
    return bool((_KATA.fullmatch(base) or _HANGUL.fullmatch(base)) and _LATIN.fullmatch(label))


def _matches(body: str, lang: str):
    # Mask without changing offsets. Match whole script runs, not fragments
    # of longer unknown words. The Japanese pass never consumes hiragana.
    body = _MASK.sub(lambda m: " " * len(m[0]), body)
    if lang in ("auto", "ja"):
        for m in _KATA.finditer(body):
            spelling = _JA.get(unicodedata.normalize("NFKC", m[0]))
            if spelling:
                yield m.start(), m[0], spelling
    if lang in ("auto", "ko"):
        for m in _HANGUL.finditer(body):
            word = m[0]
            for n in range(min(len(word), _MAX_KO), 1, -1):
                stem, tail = word[:n], word[n:]
                if stem in _KO and korean_mixed.is_noun_ending(tail):
                    yield m.start(), stem, _KO[stem]
                    break


def annotate(text: str, lang: str = "auto") -> tuple[str, int]:
    """Generate editable rules without replacing lyrics, clocks, or authored ruby."""
    if lang not in ("auto", "ja", "ko"):
        return text, 0
    # The Qt editor works in LF; preserve CRLF in direct file conversions.
    original = text
    crlf = "\r\n" in text
    text = text.replace("\r\n", "\n")
    rules = rp.collect_rules(text)
    local_bases = {entry["base"] for entry in rp.local_entries(text)}
    protected_bases = set(rules) | local_bases
    targets = {}
    for row, body, _ in rp.lyric_rows(text):
        visible = body.lstrip("\ufeff \t")
        if not visible or visible.startswith(("@", "#", "//")) or lyrics.classify(visible):
            continue
        for offset, base, source in _matches(body, lang):
            # Do not mask a shorter authored base by introducing a longer
            # base into the match priority. Exact-base protections are scoped
            # below to the occurrences where a rule actually applies.
            if not any(item != base and item in base for item in protected_bases):
                targets[row, offset, base] = source
    if not targets:
        return original, 0
    # The position editor falls back to local records for ambiguous scopes,
    # e.g. standalone 멜로디 and the unrelated longer 멜로디언 in the same line.
    bases = {key[2] for key in targets}
    _, words = rp.index_text(text, extra_bases=bases)
    def available(word):
        # A deliberately empty scoped override is protected as well.
        if word.local:
            return False
        return not any(
            (start == 0 and end is None) or
            (word.tick is not None and start <= word.tick and (end is None or word.tick < end))
            for start, end, _ in rules.get(word.base, ())
        )

    changes = {w.key: targets[w.key] for w in words if w.key in targets and available(w)}
    if not changes:
        return original, 0
    # Keep prior entries and time bounds. Bind the new readings to their
    # occurrences so adding or shifting clocks does not move the gloss.
    draft = rp.render(text, [w for w in words if w.base in bases], changes,
                      preserve_numbers=True, preserve_existing=protected_bases)
    return draft.replace("\n", "\r\n") if crlf else draft, len(changes)
