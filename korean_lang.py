"""Offline Korean language engine: Hanja-Hangul mixed text annotation (with Dueum Beopchik),
Revised Romanization of Korean (with phonological assimilation), and Hangul-to-mora acoustic mapping."""
from __future__ import annotations

import re
import unicodedata

# Unicode Hangul Syllable block (AC00..D7A3)
_HANGUL_BASE = 0xAC00
_HANGUL_END = 0xD7A3

# 19 Initial consonants (Choseong / 초성)
_LEADS = (
    "ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ",
    "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)
# 21 Medial vowels (Jungseong / 중성)
_VOWELS = (
    "ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ", "ㅙ",
    "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ", "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ",
)
# 28 Final consonants (Jongseong / 종성), index 0 = no coda
_TRAILS = (
    "", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ",
    "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ",
    "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)

_LEAD_IDX = {c: i for i, c in enumerate(_LEADS)}
_VOWEL_IDX = {c: i for i, c in enumerate(_VOWELS)}
_TRAIL_IDX = {c: i for i, c in enumerate(_TRAILS)}

# Revised Romanization of Korean (2000 National Institute of Korean Language standard)
_RR_LEAD = (
    "g", "kk", "n", "d", "tt", "r", "m", "b", "pp",
    "s", "ss", "", "j", "jj", "ch", "k", "t", "p", "h",
)
_RR_VOWEL = (
    "a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae",
    "oe", "yo", "u", "wo", "we", "wi", "yu", "eu", "ui", "i",
)
_RR_TRAIL = (
    "", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "l",
    "l", "l", "p", "l", "m", "p", "p", "t", "t", "ng", "t", "t",
    "k", "t", "p", "t",
)

# Regexes
HANGUL_RE = re.compile(r"[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]+")
HANGUL_SYL_RE = re.compile(r"[\uAC00-\uD7A3]")
HANJA_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々]+")
KOREAN_MIXED_RE = re.compile(r"[\uAC00-\uD7A3\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF]+")

# Dueum Beopchik (Initial Sound Law) vowel indices:
# 녀/뇨/뉴/니/녜 -> 여/요/유/이/예 ; 랴/려/례/료/류/리 -> 야/여/예/요/유/이
_Y_I_VOWELS = frozenset({2, 3, 6, 7, 12, 17, 20})  # ㅑ, ㅒ, ㅕ, ㅖ, ㅛ, ㅠ, ㅣ
# 라/래/로/뢰/루/르 -> 나/내/노/뇌/누/느
_R_TO_N_VOWELS = frozenset({0, 1, 8, 11, 13, 18})  # ㅏ, ㅐ, ㅗ, ㅚ, ㅜ, ㅡ

# Multi-character Korean Hanja compound readings (includes multi-reading disambiguation & irregular forms)
HANJA_WORDS: dict[str, str] = {
    # Core lyric / poetic / everyday compounds (Traditional + Simplified / Shinjitai variants)
    "韓國": "한국", "韩国": "한국", "大韓民國": "대한민국", "大韩民国": "대한민국",
    "愛情": "애정", "爱情": "애정", "愛戀": "애련", "愛恋": "애련",
    "運命": "운명", "运命": "운명", "宿命": "숙명", "天命": "천명", "生命": "생명", "革命": "혁명",
    "瞬間": "순간", "瞬间": "순간", "刹那": "찰나", "剎那": "찰나",
    "記憶": "기억", "记忆": "기억", "追憶": "추억", "追忆": "추억", "回想": "회상", "想像": "상상",
    "世界": "세계", "時間": "시간", "时间": "시간", "空間": "공간", "空间": "공간",
    "未來": "미래", "未来": "미래", "過去": "과거", "过去": "과거", "現在": "현재", "现在": "현재",
    "永遠": "영원", "永远": "영원", "永久": "영구", "無限": "무한", "无限": "무한", "無窮": "무궁", "无穷": "무궁",
    "人生": "인생", "一生": "일생", "平生": "평생", "生活": "생활", "青春": "청춘",
    "季節": "계절", "季节": "계절", "四季": "사계", "春夏秋冬": "춘하추동",
    "夢想": "몽상", "梦想": "몽상", "夢幻": "몽환", "梦幻": "몽환", "幻想": "환상", "現實": "현실", "现实": "현실",
    "花樣年華": "화양연화", "花样年华": "화양연화", "櫻花": "앵화", "樱花": "앵화", "桜花": "앵화",
    "女子": "여자", "男子": "남자", "少女": "소녀", "少年": "소년", "青年": "청년", "人間": "인간", "人间": "인간",
    "歷史": "역사", "历史": "역사", "旅行": "여행", "理由": "이유", "理想": "이상",
    "音樂": "음악", "音乐": "음악", "快樂": "쾌락", "快乐": "쾌락", "樂園": "낙원", "乐园": "낙원", "樂器": "악기", "乐器": "악기",
    "幸福": "행복", "祝福": "축복", "祝願": "축원", "祝愿": "축원", "祈禱": "기도", "祈祷": "기도",
    "秘密": "비밀", "奇蹟": "기적", "奇跡": "기적", "奇迹": "기적", "約束": "약속", "约束": "약속", "誓約": "서약", "誓约": "서약",
    "流星": "유성", "星辰": "성신", "星光": "성광", "月光": "월광", "太陽": "태양", "太阳": "태양",
    "蒼穹": "창궁", "苍穹": "창궁", "銀河": "은하", "银河": "은하", "宇宙": "우주", "地球": "지구", "天地": "천지",
    "戀愛": "연애", "恋爱": "연애", "恋愛": "연애", "初戀": "초련", "初恋": "초련", "失戀": "실련", "失恋": "실련",
    "離別": "이별", "离别": "이별", "別離": "별리", "别离": "별리", "再會": "재회", "再会": "재회",
    "孤獨": "고독", "孤独": "고독", "絕望": "절망", "絶望": "절망", "绝望": "절망", "希望": "희망",
    "自由": "자유", "眞實": "진실", "真實": "진실", "真实": "진실", "眞心": "진심", "真心": "진심",
    "感情": "감정", "感動": "감동", "感动": "감동", "感謝": "감사", "感谢": "감사", "感覺": "감각", "感觉": "감각",
    "存在": "존재", "意味": "의미", "微笑": "미소", "告白": "고백", "痕跡": "흔적", "痕迹": "흔적",
    "落葉": "낙엽", "落叶": "낙엽", "紅葉": "홍엽", "红叶": "홍엽", "白雪": "백설", "春風": "춘풍", "春风": "춘풍",
    "秋風": "추풍", "秋风": "추풍", "夜空": "야공", "夜景": "야경", "風景": "풍경", "风景": "풍경",
    "天使": "천사", "惡魔": "악마", "恶魔": "악마", "英雄": "영웅", "傳說": "전설", "传说": "전설",
    "故鄕": "고향", "故鄉": "고향", "故乡": "고향", "家族": "가족", "父母": "부모", "朋友": "붕우", "親友": "친우", "亲友": "친우",
    "旋律": "선율", "和音": "화음", "合唱": "합창", "獨唱": "독창", "独唱": "독창", "舞臺": "무대", "舞台": "무대",
    "藝術": "예술", "艺术": "예술", "文學": "문학", "文学": "문학", "詩人": "시인", "诗人": "시인", "美學": "미학", "美学": "미학",
    "因緣": "인연", "因缘": "인연", "緣分": "연분", "缘分": "연분", "偶然": "우연", "必然": "필연", "自然": "자연",
    "始作": "시작", "結局": "결국", "结局": "결국", "最後": "최후", "最后": "최후", "最初": "최초",
    "來日": "내일", "来日": "내일", "今日": "금일", "昨日": "작일", "每日": "매일", "毎日": "매일",
    "時代": "시대", "时代": "시대", "世紀": "세기", "世纪": "세기", "千年": "천년", "萬年": "만년", "万年": "만년",
    "靈魂": "영혼", "灵魂": "영혼", "霊魂": "영혼", "精神": "정신", "心臟": "심장", "心脏": "심장", "呼吸": "호흡",
    "光明": "광명", "暗黑": "암흑", "暗黒": "암흑", "黑暗": "흑암", "漆黑": "칠흑", "黎明": "여명", "黃昏": "황혼", "黄昏": "황혼",
    "夕陽": "석양", "夕阳": "석양", "朝陽": "조양", "朝阳": "조양", "殘像": "잔상", "残像": "잔상",
    # Lyric vocabulary and alternatives shown during Hangul → Hanja review
    "魔法": "마법", "所望": "소망", "午後": "오후", "午前": "오전", "世上": "세상",
    "勇氣": "용기", "容器": "용기", "勇敢": "용감", "願望": "원망", "怨望": "원망",
    "謝過": "사과", "沙果": "사과", "以上": "이상", "異常": "이상", "驛舍": "역사",
    "電話": "전화", "戰火": "전화", "歌詞": "가사", "家事": "가사", "氣道": "기도",
    "首都": "수도", "水道": "수도", "修道": "수도", "銀杏": "은행", "汽笛": "기적",
    "監査": "감사", "鑑定": "감정", "有聲": "유성", "首相": "수상", "受賞": "수상",
    "水上": "수상", "殊常": "수상", "否定": "부정", "不正": "부정", "父情": "부정",
    "寫眞": "사진", "辭典": "사전", "事前": "사전", "事典": "사전",
    "距離": "거리", "戰爭": "전쟁", "平和": "평화", "未練": "미련",
    "氣分": "기분", "表情": "표정", "感性": "감성",
    "後悔": "후회", "安心": "안심", "安寧": "안녕", "安定": "안정", "期待": "기대",
    "準備": "준비", "努力": "노력", "成功": "성공", "失敗": "실패", "挑戰": "도전",
    "可能": "가능", "所重": "소중", "必要": "필요", "重要": "중요",
    "特別": "특별", "完全": "완전", "完璧": "완벽", "簡單": "간단", "充分": "충분",
    "複雜": "복잡", "繼續": "계속", "對答": "대답", "質問": "질문", "變化": "변화",
    "選擇": "선택", "決心": "결심", "決定": "결정", "結晶": "결정", "運動": "운동",
    "學校": "학교", "學生": "학생", "敎室": "교실", "先生": "선생", "親舊": "친구",
    "生日": "생일", "禮物": "선물", "先物": "선물", "便紙": "편지", "日記": "일기",
    "天國": "천국", "地獄": "지옥", "天堂": "천당", "道路": "도로", "都市": "도시",
    "列車": "열차", "汽車": "기차", "地下鐵": "지하철", "電車": "전차", "戰車": "전차",
    "舞踊": "무용", "無用": "무용", "主人公": "주인공", "主人": "주인", "主題歌": "주제가",
    "映畫": "영화", "榮華": "영화", "童話": "동화", "同化": "동화", "小說": "소설",
    "情熱": "열정", "正直": "정직", "率直": "솔직", "親切": "친절", "純粹": "순수",
    "傷處": "상처", "治療": "치료", "悲劇": "비극", "喜劇": "희극", "運勢": "운세",
    "運轉": "운전", "方向": "방향", "中心": "중심", "最善": "최선",
    "太平洋": "태평양", "水平線": "수평선", "地平線": "지평선", "彗星": "혜성",
    "天才": "천재", "天災": "천재", "公園": "공원", "空氣": "공기",
    "透明": "투명", "色彩": "색채", "香氣": "향기", "溫氣": "온기", "溫度": "온도",
    "太陽系": "태양계", "流星雨": "유성우", "銀河水": "은하수", "時間表": "시간표",
    # Irregular / Special Korean Hanja compounds
    "六月": "유월", "十月": "시월", "困難": "곤란", "困难": "곤란",
    "承諾": "승낙", "承诺": "승낙", "許諾": "허락", "许诺": "허락",
    "木瓜": "모과", "不實": "부실", "不实": "부실", "不定": "부정", "不足": "부족", "不動": "부동", "不动": "부동",
    "不安": "불안", "不能": "불능", "不可": "불가", "不滅": "불멸", "不灭": "불멸", "不變": "불변", "不变": "불변",
    "無情": "무정", "无情": "무정", "無論": "물론", "无论": "물론", "行列": "행렬", "銀行": "은행", "银行": "은행",
    "漢江": "한강", "汉江": "한강", "南山": "남산", "釜山": "부산", "朝鮮": "조선", "朝鲜": "조선",
    "漢字": "한자", "汉字": "한자", "諺文": "언문", "谚文": "언문", "漢諺": "한언", "汉谚": "한언",
}

# Comprehensive Korean Hanja single-character reading table (~1,800+ standard 교육용 한자 + lyric/poetic + simplified variants)
# Note: readings store canonical base (pre-Dueum) forms for ㄹ/ㄴ initials where appropriate so Dueum Beopchik applies cleanly!
_HANJA_BY_READING: dict[str, str] = {
    "가": "家可歌佳街假價加架暇嫁稼柯苛伽価价",
    "각": "角各覺刻脚閣却殼각覚腳",
    "간": "間干看刊肝幹簡懇艱奸姦間间简",
    "갈": "渴葛竭갈",
    "감": "感敢甘減監鑑艦柑堪坎감减鉴舰",
    "갑": "甲岬匣",
    "강": "江强強降康剛鋼講綱姜崗강钢讲纲",
    "개": "開改個介皆蓋槪慨개开个盖概",
    "객": "客",
    "갱": "更坑羹",
    "거": "去居車巨擧拒距據巨거车举据",
    "건": "建乾件健鍵虔建건键",
    "걸": "傑乞",
    "검": "劍檢儉劍검剑检俭",
    "격": "格擊激隔격击",
    "견": "見犬堅肩絹遣牽見견见坚绢牵",
    "결": "決結潔缺결决结洁",
    "겸": "兼謙겸谦",
    "경": "京景敬輕經警鏡競境慶傾硬耕頃卿경轻经镜竞庆倾",
    "계": "界計季系繼戒械溪鷄契啓桂계计继鸡启",
    "고": "古高苦故固考告孤庫枯鼓稿姑膏顧雇고库顾",
    "곡": "谷曲哭穀곡谷",
    "곤": "困坤昆",
    "골": "骨",
    "공": "空公工功共供恐孔貢恭攻공贡",
    "과": "果過科課寡誇菓瓜과过课夸",
    "곽": "郭廓",
    "관": "觀官關管館慣冠寬貫款관观关馆惯宽贯",
    "괄": "括",
    "광": "光廣狂鑛광广矿",
    "괘": "掛卦挂",
    "괴": "怪塊壞愧괴块坏",
    "교": "交校敎橋巧郊較矯嬌교教桥较矫娇",
    "구": "口九久求救究구구區球具構舊句丘狗驅懼歐邱구区构旧驱惧欧",
    "국": "國局菊국国",
    "군": "君軍郡群군军",
    "굴": "屈窟掘",
    "궁": "宮弓窮穹궁穷",
    "권": "權卷勸券拳眷권权劝",
    "궐": "闕궐",
    "궤": "軌궤轨",
    "귀": "歸貴鬼龜귀归贵龟",
    "규": "規叫糾규规纠",
    "균": "均菌균",
    "극": "極克劇극极剧",
    "근": "近根勤斤謹僅筋근谨仅",
    "금": "金今禁錦琴禽금锦",
    "급": "及急給級汲급给级",
    "긍": "肯矜",
    "기": "氣記起期基其己幾機奇技紀寄旗企器棄旣忌欺飢祈棋騎肌岐기气记几机纪弃既饥骑",
    "긴": "緊긴紧",
    "길": "吉",
    "김": "金",
    "나": "那奈娜",
    "낙": "諾낙诺",
    "난": "難暖난难",
    "남": "南男",
    "납": "納납纳",
    "낭": "娘囊",
    "내": "內乃耐내内",
    "녀": "女",
    "년": "年",
    "념": "念",
    "녕": "寧宁",
    "노": "怒奴努",
    "농": "農濃농农浓",
    "뇌": "腦惱뇌脑恼",
    "뇨": "尿",
    "누": "誰",
    "능": "能陵",
    "니": "尼泥",
    "닉": "匿溺",
    "다": "多茶",
    "단": "單短端團段但斷壇丹旦旦檀단单团断坛",
    "달": "達달达",
    "담": "談淡擔膽潭담谈担胆",
    "답": "答踏沓",
    "당": "當堂黨糖唐당当党",
    "대": "大代對待帶隊臺貸袋戴대对带队台贷",
    "덕": "德徳",
    "도": "道度到島都圖徒導桃逃盜刀稻塗陶挑跳途屠도岛图导盗涂",
    "독": "獨讀毒督篤독独读笃",
    "돈": "頓豚敦돈顿",
    "돌": "突",
    "동": "東同動冬童洞銅凍棟동东动铜冻栋",
    "두": "頭斗豆杜두头",
    "둔": "鈍屯둔钝",
    "득": "得",
    "등": "登等燈藤騰등灯腾",
    "라": "羅螺라罗",
    "락": "樂落洛絡酪락乐络",
    "란": "亂卵蘭欄란乱兰栏",
    "람": "覽濫藍람览滥蓝",
    "랑": "浪郞廊朗狼랑郎",
    "래": "來萊래来莱",
    "랭": "冷",
    "략": "略掠",
    "량": "良量兩梁糧涼諒량两粮凉谅",
    "려": "旅麗慮勵黎侶려丽虑励侣",
    "력": "力歷曆력历",
    "련": "連練戀憐蓮聯鍊煉련连练恋怜莲联炼",
    "렬": "列烈劣裂렬",
    "렴": "廉簾렴帘",
    "렵": "獵렵猎",
    "령": "令領零靈嶺齡鈴령领灵霊岭龄铃",
    "례": "例禮隸례礼隶",
    "로": "路老勞露爐蘆虜로劳炉芦虏",
    "록": "綠錄鹿祿록绿录禄",
    "론": "論론论",
    "롱": "弄籠롱笼",
    "뢰": "雷賴뢰赖",
    "료": "料了療僚료疗",
    "룡": "龍룡龙",
    "루": "樓淚累漏陋루楼泪",
    "류": "流留類柳劉류类刘",
    "륙": "六陸륙陆",
    "륜": "倫輪륜伦轮",
    "률": "律率栗",
    "륭": "隆",
    "륵": "勒",
    "릉": "陵凌",
    "리": "理利里李離梨吏履裏璃釐리离里",
    "린": "隣鄰林麟린邻",
    "림": "林臨림临",
    "립": "立粒",
    "마": "馬魔麻磨摩마马",
    "막": "莫幕漠膜",
    "만": "萬滿晩慢漫灣蠻만万满晚湾蛮",
    "말": "末抹",
    "망": "望亡忘忙網茫妄망网",
    "매": "每매매賣買妹梅媒埋魅매卖买",
    "맥": "麥脈맥麦脉",
    "맹": "孟猛盟盲萌",
    "면": "面免眠綿勉麵면绵面",
    "멸": "滅멸灭",
    "명": "名明命鳴銘冥銘皿명鸣铭",
    "모": "母毛某模暮謀帽貌募慕모谋",
    "목": "木目牧睦沐",
    "몰": "沒没",
    "몽": "夢蒙몽梦",
    "묘": "妙描墓苗猫廟묘庙",
    "무": "無武務舞茂貿霧戊巫무无务贸雾",
    "묵": "墨默",
    "문": "文問門聞紋蚊문问门闻纹",
    "물": "物勿",
    "미": "美米未味迷微尾眉魅彌미弥",
    "민": "民敏憫민悯",
    "밀": "密蜜",
    "박": "朴博迫泊薄拍搏",
    "반": "半反班返盤般伴叛飯搬斑반盘饭",
    "발": "發拔髮발发发",
    "방": "方防放房訪芳邦旁妨彷傍방访",
    "배": "拜倍配背輩杯排培배辈",
    "백": "白百伯柏",
    "번": "番繁飜煩번翻烦",
    "벌": "伐罰벌罚",
    "범": "凡犯範泛범范",
    "법": "法",
    "벽": "壁碧璧",
    "변": "變邊辨辯변变边辩",
    "별": "別别",
    "병": "病兵並丙屏甁餅병并瓶饼",
    "보": "保步報寶普補譜보报宝补谱",
    "복": "福復服複伏腹覆卜복复",
    "본": "本",
    "봉": "奉封峰逢鳳蜂봉凤",
    "부": "父夫富部婦負副府附扶浮符腐賦赴簿敷부妇负赋",
    "북": "北",
    "분": "分粉紛奮憤奔墳분纷奋愤坟",
    "불": "不佛拂",
    "붕": "朋崩鵬붕鹏",
    "비": "非比悲飛費備鼻碑秘肥卑批避妃匪婢비飞费备",
    "빈": "貧賓頻濱빈贫宾频滨",
    "빙": "氷冰聘憑빙凭",
    "사": "四事思死使士師史司社寺私寫謝絲詞辭捨蛇砂賜似伺邪査沙紗巳사가写谢丝词辞舍赐查纱",
    "삭": "削朔",
    "산": "山産產散算酸傘산产伞",
    "살": "殺살杀",
    "삼": "三森參衫삼参",
    "상": "上相商常賞想傷像象狀床喪尙桑祥霜箱償翔詳상赏伤状丧尚偿详",
    "새": "塞",
    "색": "色索",
    "생": "生",
    "서": "西書序暑署徐庶敍瑞誓逝鼠棲서书叙栖",
    "석": "石夕席惜昔釋析석释",
    "선": "先善線船選仙鮮宣旋禪扇繕선线选鲜禅缮",
    "설": "雪說設舌설说设",
    "섬": "纖閃섬纤闪",
    "섭": "攝涉섭摄",
    "성": "成城誠省聖聲星性姓盛醒성诚圣声",
    "세": "世洗稅細勢歲세税细势岁歳",
    "소": "小少所消笑素召昭蘇燒掃騷疏蔬巢紹塑소苏烧扫骚绍",
    "속": "速續俗屬束粟속续属",
    "손": "孫損손孙损",
    "송": "松送頌誦訟송颂诵讼",
    "쇄": "刷鎖碎쇄锁",
    "쇠": "衰",
    "수": "水手數受首樹修守秀誰壽收授須愁睡需輸隨獸帥囚垂壽袖搜遂수数树谁寿须输随兽帅",
    "숙": "宿叔熟肅淑塾숙肃",
    "순": "順純旬巡瞬盾淳詢殉순顺纯询",
    "술": "術述술术",
    "숭": "崇",
    "습": "習濕襲습习湿袭",
    "승": "勝承升乘僧昇승胜",
    "시": "時詩市始示視試施是矢侍氏柿猜시时诗视试",
    "식": "食式植識息飾熄식识饰",
    "신": "信新神身臣辛晨伸申愼腎訊迅신慎肾讯",
    "실": "實室失悉실实",
    "심": "心深甚審尋심审寻",
    "십": "十拾",
    "쌍": "雙双",
    "씨": "氏",
    "아": "我兒雅亞芽牙餓俄阿娥아儿亚饿",
    "악": "惡岳嶽악恶岳",
    "안": "安案顔眼岸雁안颜",
    "알": "謁알谒",
    "암": "暗岩巖癌암岩",
    "압": "壓押압压",
    "앙": "仰央",
    "애": "愛哀涯埃애爱",
    "액": "額厄液액额",
    "앵": "櫻鶯앵樱桜莺",
    "야": "夜野也耶",
    "약": "約弱若藥躍약约药跃",
    "양": "陽洋養揚羊樣讓壤壤釀양阳养扬样让酿",
    "어": "語魚漁御於어语鱼渔于",
    "억": "億憶抑억亿忆",
    "언": "言焉諺언谚",
    "엄": "嚴엄严",
    "업": "業업业",
    "여": "余餘如與予汝輿여余与舆",
    "역": "亦易逆譯域役疫驛역译驿",
    "연": "然煙硏延燃演宴沿鉛軟緣淵燕연烟研铅软缘渊",
    "열": "熱悅閱열热悦阅",
    "염": "炎鹽染艶염盐艳",
    "엽": "葉엽叶",
    "영": "永英榮影映泳營迎詠盈嬰영荣营咏婴",
    "예": "藝譽預銳예艺誉预锐",
    "오": "五午吾誤悟烏汚娛傲오误乌污娱",
    "옥": "玉屋獄옥狱",
    "온": "溫온温",
    "옹": "翁擁옹拥",
    "와": "瓦臥卧",
    "완": "完緩玩頑완缓顽",
    "왈": "曰",
    "왕": "王往旺",
    "외": "外畏",
    "요": "要搖腰遙謠耀曜요摇遥谣",
    "욕": "欲慾浴辱욕欲",
    "용": "用容勇庸踊湧용涌",
    "우": "友右雨牛又優憂遇郵羽偶宇愚禹우优忧邮",
    "욱": "旭郁",
    "운": "雲運韻운云运韵",
    "웅": "雄",
    "원": "元原願遠園圓院源員怨援援冤원愿远园圆员",
    "월": "月越",
    "위": "位危爲偉威胃慰委圍違衛僞緯위为伟围违卫伪纬",
    "유": "有由油遊幼遺唯乳柔儒維幽誘猶裕愈愉유游遗维诱犹",
    "육": "肉育",
    "윤": "潤閏尹윤润闰",
    "융": "融",
    "은": "銀恩隱은银隐",
    "을": "乙",
    "음": "音陰飲吟淫음阴饮",
    "읍": "邑泣",
    "응": "應凝응应",
    "의": "義意醫衣議依宜疑儀誼椅의义医议仪谊",
    "이": "二以已耳異移而夷貳이异贰",
    "익": "益翼",
    "인": "人仁印因認引忍寅姻咽인认",
    "일": "一日一逸",
    "임": "任賃壬임赁",
    "입": "入",
    "자": "子自字者慈姿資姿紫刺磁滋諮姉咨자资咨姐",
    "작": "作昨爵酌",
    "잔": "殘盞잔残盏",
    "잠": "暫潛蠶잠暂潜蚕",
    "잡": "雜잡杂",
    "장": "長場章將張壯莊裝藏障腸獎掌丈葬臟帳妝장长场将张壮庄装藏肠奖脏帐妆",
    "재": "在再才材財栽載災宰裁재财载灾",
    "쟁": "爭쟁争",
    "저": "低著貯底抵姐저贮",
    "적": "的赤敵適積跡寂摘滴籍績賊笛적敌适积迹绩贼",
    "전": "前全電戰傳田展轉錢典專殿煎栓전电战传转钱专",
    "절": "節絕絶切折竊절节绝窃",
    "점": "點占店漸점点渐",
    "접": "接蝶",
    "정": "正定情政精靜庭丁程頂整貞停井訂晶廷亭淨偵釘征艇挺정静顶订净侦钉",
    "제": "第題弟帝祭制除諸製際提濟齊劑堤제题诸制际济齐剂",
    "조": "朝祖早造鳥調照助操條組兆租潮燥彫趙弔兆조鸟调条组赵吊",
    "족": "族足",
    "존": "存尊",
    "졸": "卒拙",
    "종": "種終宗鐘從縱蹤종种终钟从纵踪",
    "좌": "左坐座佐",
    "죄": "罪",
    "주": "主住注晝朱走酒州舟周柱株洲宙珠駐鑄奏宙주昼驻铸",
    "죽": "竹",
    "준": "準俊遵준准",
    "중": "中重衆仲증중众",
    "즉": "即卽",
    "증": "增曾證贈症蒸증证赠",
    "지": "之知地紙志至指止枝持智池支脂誌址遲遲芝誌지纸志迟",
    "직": "直職織직职织",
    "진": "眞真進盡陣珍振震鎭津診塵陳진进尽阵镇诊尘陈",
    "질": "質疾秩질质",
    "집": "集執집执",
    "징": "徵懲징征惩",
    "차": "此差次車借且遮차车",
    "착": "着錯捉착错",
    "찬": "贊讚餐燦찬赞灿",
    "찰": "察刹剎擦",
    "참": "參慘慙참参惨",
    "창": "昌唱窓창창創蒼倉暢창窗创苍仓畅",
    "채": "採彩菜債채采债",
    "책": "責策冊책责册",
    "처": "處妻처处",
    "척": "尺斥拓隻척只",
    "천": "天千川泉淺賤踐遷薦천浅贱践迁荐",
    "철": "鐵哲徹撤철铁彻",
    "첨": "尖添簽첨签",
    "첩": "妾牒",
    "청": "靑青淸清晴聽請廳청听请厅",
    "체": "體替滯遞涕체体滞递",
    "초": "初草招超焦礎抄肖초础",
    "촉": "促觸燭囑촉触烛嘱",
    "촌": "寸村",
    "총": "總聰銃叢총总聪枪丛",
    "최": "最催",
    "추": "秋追推抽醜墜樞추丑坠枢",
    "축": "祝畜築縮蓄軸逐축筑缩轴",
    "춘": "春",
    "출": "出",
    "충": "忠充蟲衝충虫冲",
    "취": "取吹就趣醉翠취醉",
    "측": "側測측侧测",
    "층": "層층层",
    "치": "治致置齒値恥稚馳癡치齿值耻驰痴",
    "칙": "則칙则",
    "친": "親친亲",
    "칠": "七漆",
    "침": "侵針沈寢浸枕침针沉寝",
    "칭": "稱칭称",
    "쾌": "快",
    "타": "他打妥墮타堕",
    "탁": "卓濁託탁浊托",
    "탄": "炭彈嘆歎誕탄弹叹诞",
    "탈": "脫奪탈脱夺",
    "탐": "探貪탐贪",
    "탑": "塔",
    "탕": "湯탕汤",
    "태": "太泰態怠胎태态",
    "택": "宅擇澤택择泽",
    "토": "土討吐토讨",
    "통": "通統痛筒통统",
    "퇴": "退",
    "투": "投透鬪闘투斗",
    "특": "特",
    "파": "波破派播罷頗파罢颇",
    "판": "判板版販판贩",
    "팔": "八",
    "패": "敗貝霸패败贝",
    "팽": "膨",
    "편": "便片篇編偏遍편编",
    "평": "平評坪평评",
    "폐": "閉廢弊肺幣蔽폐闭废币",
    "포": "布抱包砲飽捕胞浦抛포炮饱",
    "폭": "暴爆幅",
    "표": "表票標漂표标",
    "품": "品",
    "풍": "風豊豐풍风丰",
    "피": "皮彼疲被避피",
    "필": "必筆匹畢필笔毕",
    "하": "下夏河何賀荷霞하贺",
    "학": "學鶴학学鹤",
    "한": "韓漢寒限恨閑旱汗한韩汉闲",
    "할": "割",
    "함": "含咸陷艦함舰",
    "합": "合",
    "항": "港恒航項抗巷항项",
    "해": "海害解亥該諧骸해该谐",
    "핵": "核",
    "행": "行幸",
    "향": "向香鄕鄉響享향乡响",
    "허": "許虛허许虚",
    "헌": "憲獻軒헌宪献轩",
    "험": "險驗험险验",
    "혁": "革",
    "현": "現賢顯縣懸弦玄현现贤显县悬",
    "혈": "血穴",
    "혐": "嫌",
    "협": "協脅峽협协胁峡",
    "형": "兄形刑螢衡亨형萤",
    "혜": "惠慧혜",
    "호": "戶好號湖虎呼護豪毫浩互胡弧호户号护",
    "혹": "或惑",
    "혼": "婚魂混昏",
    "홀": "忽",
    "홍": "紅洪鴻弘홍红鸿",
    "화": "火化花和話畫華貨靴禾禍화话画华货祸",
    "확": "確擴穫확确扩获",
    "환": "歡換還環患幻丸喚환欢换还环唤",
    "활": "活",
    "황": "黃皇荒況慌晃황黄况",
    "회": "回會繪悔懷灰晦회会绘怀",
    "획": "劃獲획划获",
    "횡": "橫횡横",
    "효": "孝效曉효晓",
    "후": "後厚候侯朽후后",
    "훈": "訓勳훈训勋",
    "훼": "毁毀",
    "휘": "輝揮휘辉挥",
    "휴": "休携攜휴携",
    "흉": "凶胸",
    "흑": "黑黒",
    "흔": "欣痕",
    "흡": "吸",
    "흥": "興흥兴",
    "희": "希喜熙戲稀姬희戏",
}

HANJA_CHAR_MAP: dict[str, str] = {}
for _rd, _chars in _HANJA_BY_READING.items():
    for _ch in _chars:
        if "\u4E00" <= _ch <= "\u9FFF" or "\u3400" <= _ch <= "\u4DBF" or "\uF900" <= _ch <= "\uFAFF":
            HANJA_CHAR_MAP.setdefault(_ch, _rd)


def is_hangul_syllable(ch: str) -> bool:
    if not ch or len(ch) != 1:
        return False
    code = ord(ch)
    return _HANGUL_BASE <= code <= _HANGUL_END


def has_hangul(text: str) -> bool:
    return bool(HANGUL_RE.search(text or ""))


def has_hanja(text: str) -> bool:
    return bool(HANJA_RE.search(text or ""))


def decompose_hangul(ch: str) -> tuple[int, int, int] | None:
    if not is_hangul_syllable(ch):
        return None
    offset = ord(ch) - _HANGUL_BASE
    lead = offset // 588
    vowel = (offset % 588) // 28
    trail = offset % 28
    return lead, vowel, trail


def compose_hangul(lead: int, vowel: int, trail: int = 0) -> str:
    return chr(_HANGUL_BASE + (lead * 21 + vowel) * 28 + trail)


def apply_dueum(syllable: str) -> str:
    """Apply Korean Initial Sound Law (두음법칙) to a word-initial Hanja Hangul syllable."""
    jamo = decompose_hangul(syllable)
    if jamo is None:
        return syllable
    lead, vowel, trail = jamo
    # ㄴ (2) before ㅑ/ㅒ/ㅕ/ㅖ/ㅛ/ㅠ/ㅣ -> ㅇ (11)
    if lead == 2 and vowel in _Y_I_VOWELS:
        return compose_hangul(11, vowel, trail)
    # ㄹ (5) before ㅑ/ㅒ/ㅕ/ㅖ/ㅛ/ㅠ/ㅣ -> ㅇ (11)
    if lead == 5 and vowel in _Y_I_VOWELS:
        return compose_hangul(11, vowel, trail)
    # ㄹ (5) before ㅏ/ㅐ/ㅗ/ㅚ/ㅜ/ㅡ -> ㄴ (2)
    if lead == 5 and vowel in _R_TO_N_VOWELS:
        return compose_hangul(2, vowel, trail)
    return syllable


def hanja_run_to_hangul(run: str, overrides: dict[str, str] | None = None) -> str:
    """Convert a pure Hanja run (e.g. '愛情', '歷史', '不定') to Korean Hangul with Dueum Beopchik."""
    if not run:
        return ""
    ov = overrides or {}
    if run in ov and has_hangul(ov[run]):
        return ov[run]
    if run in HANJA_WORDS:
        return HANJA_WORDS[run]

    n = len(run)
    out: list[str] = []
    i = 0
    while i < n:
        matched = False
        # Longest-match compound words (overrides first, then built-in HANJA_WORDS)
        for length in range(min(4, n - i), 1, -1):
            sub = run[i : i + length]
            if sub in ov and has_hangul(ov[sub]):
                out.append(ov[sub])
                i += length
                matched = True
                break
            if sub in HANJA_WORDS:
                out.append(HANJA_WORDS[sub])
                i += length
                matched = True
                break
        if matched:
            continue

        ch = run[i]
        rd = ov.get(ch) if (ch in ov and has_hangul(ov[ch])) else HANJA_CHAR_MAP.get(ch, "")
        if not rd:
            # Unknown Hanja stays unmapped (caller can warn user to proofread)
            out.append(ch)
            i += 1
            continue

        # Special '不' rule: 부 before ㄷ/ㅈ initial, else 불
        if ch == "不" and i + 1 < n:
            nxt_rd = ov.get(run[i + 1]) or HANJA_CHAR_MAP.get(run[i + 1], "")
            nxt_j = decompose_hangul(nxt_rd[0]) if nxt_rd else None
            if nxt_j is not None and nxt_j[0] in (3, 12):  # ㄷ, ㅈ
                rd = "부"
            else:
                rd = "불"
        elif i == 0:
            rd = apply_dueum(rd)

        out.append(rd)
        i += 1
    return "".join(out)


def extract_hanja_ruby_spans(
    text: str,
    overrides: dict[str, str] | None = None,
) -> list[tuple[int, int, str, str]]:
    """Find every Hanja run in Korean/mixed text.
    Returns list of (start, end, hanja_surface, hangul_reading) where hangul_reading is '' if unknown.
    """
    spans: list[tuple[int, int, str, str]] = []
    for m in HANJA_RE.finditer(text or ""):
        surf = m.group(0)
        conv = hanja_run_to_hangul(surf, overrides=overrides)
        # Only report a clean Hangul reading if all chars resolved to Hangul
        if conv and all(is_hangul_syllable(c) for c in conv):
            spans.append((m.start(), m.end(), surf, conv))
        else:
            spans.append((m.start(), m.end(), surf, ""))
    return spans


def hanja_to_hangul_text(text: str, overrides: dict[str, str] | None = None) -> str:
    """Replace all Hanja runs in text with their Hangul readings (leaving Hangul/English/punct intact)."""
    if not text or not has_hanja(text):
        return text
    parts: list[str] = []
    cursor = 0
    for s, e, surf, rd in extract_hanja_ruby_spans(text, overrides=overrides):
        if s > cursor:
            parts.append(text[cursor:s])
        parts.append(rd if rd else surf)
        cursor = e
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


# ---------------------------------------------------------------------------
# Korean Phonological Assimilation & Revised Romanization (RR)
# ---------------------------------------------------------------------------

# Representative single coda (음절의 끝소리 규칙): trail index -> (final_coda_trail_idx, liaison_lead_idx)
_DOUBLE_CODA_SPLIT: dict[int, tuple[int, int]] = {
    3: (1, 9),    # ㄳ -> ㄱ + ㅅ
    5: (4, 12),   # ㄵ -> ㄴ + ㅈ
    6: (4, 18),   # ㄶ -> ㄴ + ㅎ
    9: (8, 0),    # ㄺ -> ㄹ + ㄱ
    10: (8, 6),   # ㄻ -> ㄹ + ㅁ
    11: (8, 7),   # ㄼ -> ㄹ + ㅂ
    12: (8, 9),   # ㄽ -> ㄹ + ㅅ
    13: (8, 16),  # ㄾ -> ㄹ + ㅌ
    14: (8, 17),  # ㄿ -> ㄹ + ㅍ
    15: (8, 18),  # ㅀ -> ㄹ + ㅎ
    18: (17, 9),  # ㅄ -> ㅂ + ㅅ
}

_DOUBLE_CODA_REDUCE: dict[int, int] = {
    3: 1,   # ㄳ -> ㄱ
    5: 4,   # ㄵ -> ㄴ
    6: 4,   # ㄶ -> ㄴ
    9: 1,   # ㄺ -> ㄱ
    10: 16, # ㄻ -> ㅁ
    11: 8,  # ㄼ -> ㄹ
    12: 8,  # ㄽ -> ㄹ
    13: 8,  # ㄾ -> ㄹ
    14: 17, # ㄿ -> ㅂ
    15: 8,  # ㅀ -> ㄹ
    18: 17, # ㅄ -> ㅂ
}

# Single coda trail idx -> onset lead idx for liaison (연음)
_TRAIL_TO_LEAD: dict[int, int] = {
    1: 0,   # ㄱ
    2: 1,   # ㄲ
    4: 2,   # ㄴ
    7: 3,   # ㄷ
    8: 5,   # ㄹ
    16: 6,  # ㅁ
    17: 7,  # ㅂ
    19: 9,  # ㅅ
    20: 10, # ㅆ
    22: 12, # ㅈ
    23: 14, # ㅊ
    24: 15, # ㅋ
    25: 16, # ㅌ
    26: 17, # ㅍ
}

# Coda neutralization classes (ㄱ/ㄷ/ㅂ representative)
_K_CODAS = frozenset({1, 2, 3, 9, 24})
_T_CODAS = frozenset({7, 19, 20, 22, 23, 25, 27})
_P_CODAS = frozenset({14, 17, 18, 26})

# Aspiration map: lead -> aspirated lead
_ASPIRATE_LEAD: dict[int, int] = {
    0: 15,  # ㄱ -> ㅋ
    3: 16,  # ㄷ -> ㅌ
    7: 17,  # ㅂ -> ㅍ
    12: 14, # ㅈ -> ㅊ
}
_ASPIRATE_TRAIL_TO_LEAD: dict[int, int] = {
    1: 15,  # ㄱ + ㅎ -> ㅋ
    7: 16,  # ㄷ + ㅎ -> ㅌ
    17: 17, # ㅂ + ㅎ -> ㅍ
    22: 14, # ㅈ + ㅎ -> ㅊ
}


def _apply_korean_phonology(jamos: list[list[int]]) -> list[list[int]]:
    """Apply core Korean phonological assimilation rules across adjacent Hangul syllables in a word."""
    n = len(jamos)
    if n <= 1:
        return jamos
    seq = [list(j) for j in jamos]
    for i in range(n - 1):
        l1, v1, t1 = seq[i]
        l2, v2, t2 = seq[i + 1]
        if t1 == 0:
            continue

        # 1. Palatalization (구개음화): ㄷ/ㅌ + 이/히 -> 지/치
        if t1 == 7 and l2 == 11 and v2 in (20, 6):  # ㄷ + 이/여
            seq[i][2] = 0
            seq[i + 1][0] = 12  # ㅈ
            continue
        if t1 == 25 and l2 == 11 and v2 in (20, 6):  # ㅌ + 이/여
            seq[i][2] = 0
            seq[i + 1][0] = 14  # ㅊ
            continue
        if t1 == 7 and l2 == 18 and v2 == 20:  # ㄷ + 히 -> 치
            seq[i][2] = 0
            seq[i + 1][0] = 14  # ㅊ
            continue

        # 2. ㅎ coda interactions (좋아 -> 조아, 좋다 -> 조타, 많아 -> 마나, 많고 -> 만코)
        if t1 in (27, 6, 15):  # ㅎ, ㄶ, ㅀ
            base_t = 0 if t1 == 27 else (4 if t1 == 6 else 8)
            if l2 == 11:  # + ㅇ (vowel): ㅎ drops, base_t liaises if present
                if base_t in _TRAIL_TO_LEAD:
                    seq[i][2] = 0
                    seq[i + 1][0] = _TRAIL_TO_LEAD[base_t]
                else:
                    seq[i][2] = 0
                continue
            if l2 in _ASPIRATE_LEAD:  # + ㄱ/ㄷ/ㅂ/ㅈ -> ㅋ/ㅌ/ㅍ/ㅊ
                seq[i][2] = base_t
                seq[i + 1][0] = _ASPIRATE_LEAD[l2]
                continue
            if l2 == 9:  # + ㅅ -> ㅆ
                seq[i][2] = base_t
                seq[i + 1][0] = 10
                continue

        # 3. Coda + ㅎ onset aspiration (축하 -> 추카, 입학 -> 이팍)
        if l2 == 18 and t1 in _ASPIRATE_TRAIL_TO_LEAD:
            seq[i][2] = 0
            seq[i + 1][0] = _ASPIRATE_TRAIL_TO_LEAD[t1]
            continue

        # 4. Liaison (연음) before vowel-initial ㅇ (never for ㅇ coda = 21!)
        if l2 == 11 and t1 != 21:
            if t1 in _DOUBLE_CODA_SPLIT:
                keep_t, move_l = _DOUBLE_CODA_SPLIT[t1]
                seq[i][2] = keep_t
                seq[i + 1][0] = move_l
            elif t1 in _TRAIL_TO_LEAD:
                seq[i][2] = 0
                seq[i + 1][0] = _TRAIL_TO_LEAD[t1]
            continue

        # Reduce double coda before consonants
        if t1 in _DOUBLE_CODA_REDUCE:
            t1 = _DOUBLE_CODA_REDUCE[t1]
            seq[i][2] = t1

        # 5. Liquidization (유음화): ㄴ+ㄹ or ㄹ+ㄴ -> ㄹ+ㄹ
        if t1 == 4 and l2 == 5:  # ㄴ + ㄹ -> ㄹ + ㄹ
            seq[i][2] = 8
            seq[i + 1][0] = 5
            continue
        if t1 == 8 and l2 == 2:  # ㄹ + ㄴ -> ㄹ + ㄹ
            seq[i + 1][0] = 5
            continue

        # 6. Nasalization (비음화): ㄱ/ㄷ/ㅂ coda + ㄴ/ㅁ/ㄹ onset
        if l2 in (2, 6):  # ㄴ, ㅁ
            if t1 in _K_CODAS:
                seq[i][2] = 21  # ㅇ
            elif t1 in _T_CODAS:
                seq[i][2] = 4   # ㄴ
            elif t1 in _P_CODAS:
                seq[i][2] = 16  # ㅁ
        elif l2 == 5:  # + ㄹ after ㅁ/ㅇ/ㄱ/ㅂ/ㄷ -> ㄹ becomes ㄴ (+ nasalization)
            if t1 in (16, 21):
                seq[i + 1][0] = 2
            elif t1 in _K_CODAS:
                seq[i][2] = 21
                seq[i + 1][0] = 2
            elif t1 in _P_CODAS:
                seq[i][2] = 16
                seq[i + 1][0] = 2
            elif t1 in _T_CODAS:
                seq[i][2] = 4
                seq[i + 1][0] = 2

    return seq


def romanize_hangul_word(word: str) -> str:
    """Romanize a pure Hangul word using Revised Romanization with phonological assimilation."""
    jamos: list[list[int]] = []
    for ch in word:
        d = decompose_hangul(ch)
        if d is None:
            return word
        jamos.append([d[0], d[1], d[2]])
    if not jamos:
        return ""
    phono = _apply_korean_phonology(jamos)
    out: list[str] = []
    for idx, (l_i, v_i, t_i) in enumerate(phono):
        lead_s = _RR_LEAD[l_i]
        # ㄹ+ㄹ across syllable boundary renders as 'll' (e.g. 신라 -> silla, 하늘로 -> haneullo)
        if idx > 0 and phono[idx - 1][2] == 8 and l_i == 5:
            lead_s = "l"
        vowel_s = _RR_VOWEL[v_i]
        trail_s = _RR_TRAIL[t_i]
        out.append(lead_s + vowel_s + trail_s)
    return "".join(out)


def romanize_korean(text: str, overrides: dict[str, str] | None = None) -> str:
    """Convert Korean text (pure Hangul or Hanja-Hangul mixed) into Revised Romanization."""
    if not text or not text.strip():
        return ""
    hangul_resolved = hanja_to_hangul_text(text, overrides=overrides)
    tokens = re.findall(r"[\uAC00-\uD7A3]+|[A-Za-z0-9'’\-]+|\s+|[^\s\uAC00-\uD7A3A-Za-z0-9]+", hangul_resolved)
    out: list[str] = []
    for tok in tokens:
        if HANGUL_SYL_RE.search(tok):
            out.append(romanize_hangul_word(tok))
        elif tok.isspace():
            out.append(" ")
        elif re.fullmatch(r"[A-Za-z0-9'’\-]+", tok):
            out.append(tok)
        else:
            # Skip decorative CJK/Korean brackets/punctuation in romaji line, keep simple punctuation spaced
            if tok in ("(", ")", "（", "）", ",", "!", "?", "~", "…"):
                continue
    return re.sub(r"\s+", " ", "".join(out)).strip()


# ---------------------------------------------------------------------------
# Korean Hangul -> Acoustic Japanese Mora Proxy (for Cross-Lingual CTC Alignment)
# ---------------------------------------------------------------------------

# Map Korean (lead_idx, vowel_group) -> closest Japanese hiragana mora(e)
_KO_VOWEL_TO_JA = (
    "あ",   # 0 ㅏ a
    "え",   # 1 ㅐ ae
    "や",   # 2 ㅑ ya
    "え",   # 3 ㅒ yae
    "お",   # 4 ㅓ eo
    "え",   # 5 ㅔ e
    "よ",   # 6 ㅕ yeo
    "え",   # 7 ㅖ ye
    "お",   # 8 ㅗ o
    "わ",   # 9 ㅘ wa
    "え",   # 10 ㅙ wae
    "え",   # 11 ㅚ oe
    "よ",   # 12 ㅛ yo
    "う",   # 13 ㅜ u
    "お",   # 14 ㅝ wo
    "え",   # 15 ㅞ we
    "い",   # 16 ㅟ wi
    "ゆ",   # 17 ㅠ yu
    "う",   # 18 ㅡ eu
    "い",   # 19 ㅢ ui
    "い",   # 20 ㅣ i
)

# 5-vowel row table for each Korean onset consonant: (a, i, u, e, o)
_KO_LEAD_ROWS: dict[int, tuple[str, str, str, str, str]] = {
    0: ("が", "ぎ", "ぐ", "げ", "ご"),   # ㄱ
    1: ("か", "き", "く", "け", "こ"),   # ㄲ
    2: ("な", "に", "ぬ", "ね", "の"),   # ㄴ
    3: ("だ", "じ", "づ", "で", "ど"),   # ㄷ
    4: ("た", "ち", "つ", "て", "と"),   # ㄸ
    5: ("ら", "り", "る", "れ", "ろ"),   # ㄹ
    6: ("ま", "み", "む", "め", "も"),   # ㅁ
    7: ("ば", "び", "ぶ", "べ", "ぼ"),   # ㅂ
    8: ("ぱ", "ぴ", "ぷ", "ぺ", "ぽ"),   # ㅃ
    9: ("さ", "し", "す", "せ", "そ"),   # ㅅ
    10: ("さ", "し", "す", "せ", "そ"),  # ㅆ
    11: ("あ", "い", "う", "え", "お"),  # ㅇ
    12: ("じゃ", "じ", "じゅ", "じぇ", "じょ"),  # ㅈ
    13: ("ちゃ", "ち", "ちゅ", "ちぇ", "ちょ"),  # ㅉ
    14: ("ちゃ", "ち", "ちゅ", "ちぇ", "ちょ"),  # ㅊ
    15: ("か", "き", "く", "け", "こ"),  # ㅋ
    16: ("た", "ち", "つ", "て", "と"),  # ㅌ
    17: ("ぱ", "ぴ", "ぷ", "ぺ", "ぽ"),  # ㅍ
    18: ("は", "ひ", "ふ", "へ", "ほ"),  # ㅎ
}

_KO_VOWEL_5_IDX = (
    0, 3, 0, 3, 4, 3, 4, 3, 4, 0, 3, 3, 4, 2, 4, 3, 1, 2, 2, 1, 1
)


def hangul_to_ctc_morae(text: str, overrides: dict[str, str] | None = None) -> str:
    """Convert Korean Hangul / Hanja-Hangul syllable(s) into acoustic Japanese hiragana morae for CTC scoring."""
    resolved = hanja_to_hangul_text(text, overrides=overrides)
    out: list[str] = []
    for ch in resolved:
        d = decompose_hangul(ch)
        if d is None:
            continue
        l_i, v_i, t_i = d
        v5 = _KO_VOWEL_5_IDX[v_i]
        row = _KO_LEAD_ROWS.get(l_i, ("あ", "い", "う", "え", "お"))
        if l_i == 11:
            base = _KO_VOWEL_TO_JA[v_i]
        else:
            base = row[v5]
        out.append(base)
        # Coda acoustic approximation
        if t_i in (4, 5, 6, 16, 21):  # ㄴ, ㅁ, ㅇ nasals
            out.append("ん")
        elif t_i in (8, 11, 12, 13, 15):  # ㄹ liquid
            out.append("る")
        elif t_i != 0:  # stops ㄱ/ㄷ/ㅂ
            out.append("っ")
    return "".join(out)
