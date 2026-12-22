"""Offline Multilingual (zh / en / ko / ja) Lyric Language Detection, Tokenization, Pinyin/G2P,
and Hybrid Cross-Lingual CTC + Acoustic Spectral-Onset Viterbi Forced Alignment."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable
import unicodedata

import numpy as np

import korean_lang
import lyrics
import model_kit
import readings
import singing

SUPPORTED_LANGS = ("auto", "ja", "zh", "en", "ko")
LANG_LABELS: dict[str, str] = {
    "auto": "自动识别",
    "ja": "日语 (JA)",
    "zh": "中文 (ZH)",
    "en": "英语 (EN)",
    "ko": "韩语 (KO)",
}

_KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
_HANGUL_RE = re.compile(r"[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]")
_HAN_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_EN_WORD_RE = re.compile(r"[A-Za-zＡ-Ｚａ-ｚ]+(?:['’\-][A-Za-zＡ-Ｚａ-ｚ]+)*")


def _clean_body_for_lang(text: str) -> str:
    lines: list[str] = []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("@") or s.lower().startswith("[kana:"):
            continue
        p = lyrics.plain(s).strip()
        if not p or lyrics.META.fullmatch(p):
            continue
        lines.append(p)
    return "\n".join(lines)


def detect_language(text: str) -> str:
    """Detect primary lyric language: 'ja' | 'ko' | 'zh' | 'en'."""
    body = _clean_body_for_lang(text)
    if not body:
        return "ja"
    n_hangul = len(_HANGUL_RE.findall(body))
    n_kana = len(_KANA_RE.findall(body))
    n_han = len(_HAN_RE.findall(body))
    n_latin = len(_LATIN_RE.findall(body))
    total = n_hangul + n_kana + n_han + n_latin
    if total == 0:
        return "ja"

    # Korean: Hangul present (covers both pure Hangul and Hanja-Hangul mixed text!)
    if n_hangul >= 2 or (n_hangul >= 1 and n_kana == 0 and n_hangul / max(1, total) >= 0.08):
        if n_hangul >= n_kana:
            return "ko"
    # Japanese: Kana present
    if n_kana >= 2 or (n_kana >= 1 and n_kana / max(1, total) >= 0.05):
        return "ja"
    # Chinese: Han characters dominant without Kana or Hangul
    if n_han >= 1 and n_han >= n_latin * 0.25:
        return "zh"
    # English: Latin letters
    if n_latin >= 2:
        return "en"
    return "ja"


def detect_line_language(line_text: str, doc_lang: str = "ja") -> str:
    """Detect language of an individual line while inheriting document default for pure-Han lines."""
    p = lyrics.plain(line_text or "").strip()
    if not p:
        return doc_lang
    n_hangul = len(_HANGUL_RE.findall(p))
    n_kana = len(_KANA_RE.findall(p))
    n_han = len(_HAN_RE.findall(p))
    n_latin = len(_LATIN_RE.findall(p))
    if n_hangul > 0 and n_hangul >= n_kana:
        return "ko"
    if n_kana > 0:
        return "ja"
    if n_han > 0:
        return doc_lang if doc_lang in ("ja", "ko", "zh") else "zh"
    if n_latin > 0:
        return "en"
    return doc_lang


# ---------------------------------------------------------------------------
# Offline Mandarin Chinese Pinyin Table (~1,400+ common song/lyric characters)
# ---------------------------------------------------------------------------

_ZH_BY_PINYIN: dict[str, str] = {
    "a": "啊阿呵吖",
    "ai": "爱愛哀挨唉埃矮艾碍礙",
    "an": "安暗岸案按氨俺黯",
    "ang": "昂",
    "ao": "傲奥奧熬凹袄襖",
    "ba": "把吧八巴拔霸爸罢罷芭",
    "bai": "白百败敗摆擺拜柏",
    "ban": "半伴办辦班般板斑扮瓣搬",
    "bang": "帮幫绑綁榜棒傍",
    "bao": "抱保报報宝寶包薄暴爆饱飽苞",
    "bei": "被背悲北杯备備倍辈輩卑贝貝",
    "ben": "本奔笨",
    "beng": "崩蹦",
    "bi": "比必闭閉笔筆彼避壁碧逼鼻毕畢币幣",
    "bian": "变變边邊遍编編便辨辩辯鞭",
    "biao": "表标標飘飄飙飆",
    "bie": "别別憋",
    "bin": "滨濱宾賓缤繽",
    "bing": "冰并並病兵饼餅屏",
    "bo": "波播薄泊博玻璃拨撥脖",
    "bu": "不步补補布部捕怖堡",
    "ca": "擦",
    "cai": "才彩采採猜菜财財裁踩",
    "can": "残殘惨慘灿燦参參餐",
    "cang": "藏苍蒼沧滄仓倉",
    "cao": "草操曹槽",
    "ce": "侧側测測策册冊",
    "ceng": "曾层層",
    "cha": "差查茶插刹剎叉诧詫",
    "chai": "拆柴钗釵",
    "chan": "缠纏颤顫产產蝉蟬禅禪",
    "chang": "唱长長场場常尝嘗肠腸偿償畅暢",
    "chao": "朝潮超吵抄嘲巢",
    "che": "车車彻徹撤扯",
    "chen": "尘塵沉晨陈陳衬襯趁",
    "cheng": "成城程承称稱乘撑撐诚誠澄橙",
    "chi": "痴癡迟遲持吃池尺赤翅炽熾",
    "chong": "重冲沖充宠寵虫蟲崇",
    "chou": "愁抽筹籌丑醜稠酬",
    "chu": "出初处處触觸除楚储儲雏雛",
    "chuan": "穿传傳船川串喘",
    "chuang": "窗创創闯闖床",
    "chui": "吹垂锤錘炊",
    "chun": "春纯純唇醇蠢",
    "ci": "此词詞次刺辞辭慈瓷磁赐賜",
    "cong": "从從匆葱蔥聪聰丛叢",
    "cu": "粗促醋簇",
    "cuan": "窜竄",
    "cui": "脆催翠摧璀悴",
    "cun": "存村寸",
    "cuo": "错錯措挫搓",
    "da": "大打答达達搭",
    "dai": "带帶代待戴袋呆贷貸",
    "dan": "但单單淡担擔弹彈丹旦胆膽诞誕",
    "dang": "当當荡蕩挡擋党黨档檔",
    "dao": "到道倒岛島刀导導盗盜祷禱稻",
    "de": "的地得德",
    "deng": "等灯燈登瞪",
    "di": "地底低第滴敌敵抵递遞帝弟笛",
    "dian": "点點电電店典颠顛垫墊殿",
    "diao": "掉调調雕吊钓釣凋",
    "die": "蝶跌叠疊爹",
    "ding": "定顶頂盯订訂丁叮鼎",
    "diu": "丢丟",
    "dong": "动動懂东東冬洞冻凍董",
    "dou": "都斗鬥豆抖陡",
    "du": "独獨读讀度渡毒赌賭堵肚督",
    "duan": "断斷短段端",
    "dui": "对對队隊堆兑兌",
    "dun": "顿頓盾蹲钝鈍",
    "duo": "多朵躲夺奪堕墮度",
    "e": "恶惡饿餓鹅鵝额額扼",
    "en": "恩嗯",
    "er": "而儿兒耳二尔爾",
    "fa": "发發法乏罚罰伐",
    "fan": "翻繁反泛凡烦煩帆范範返饭飯犯",
    "fang": "放方房防访訪芳仿妨纺紡",
    "fei": "飞飛非费費废廢菲啡肥肺",
    "fen": "分纷紛份粉奋奮愤憤芬氛焚",
    "feng": "风風枫楓疯瘋封峰丰豐逢奉缝縫凤鳳",
    "fo": "佛",
    "fou": "否",
    "fu": "浮复復服福付负負副扶符腐赋賦附父夫妇婦富伏腹抚撫拂",
    "ga": "嘎",
    "gai": "该該改盖蓋概钙鈣",
    "gan": "感敢干幹甘赶趕肝杆柑",
    "gang": "刚剛港钢鋼岗崗纲綱",
    "gao": "高告搞稿膏糕",
    "ge": "歌个個格隔割各哥阁閣革葛鸽鴿",
    "gei": "给給",
    "gen": "跟根",
    "geng": "更耕耿梗",
    "gong": "共公工功宫宮攻供恭弓贡貢",
    "gou": "够夠构構沟溝勾狗购購",
    "gu": "孤故古骨鼓顾顧固谷估姑雇辜",
    "gua": "挂掛刮瓜寡",
    "guai": "怪乖拐",
    "guan": "关關观觀管馆館惯慣冠贯貫灌",
    "guang": "光广廣逛",
    "gui": "归歸贵貴轨軌规規鬼瑰跪桂",
    "gun": "滚滾棍",
    "guo": "过過果国國锅鍋裹郭",
    "ha": "哈",
    "hai": "海还還害孩骸骇駭咳",
    "han": "寒含汗喊汉漢憾涵旱悍韩韓",
    "hang": "航行杭",
    "hao": "好号號毫浩豪耗",
    "he": "和河合何喝荷核盒贺賀赫褐",
    "hei": "黑嘿",
    "hen": "很恨痕狠",
    "heng": "横橫恒恆哼衡",
    "hong": "红紅虹轰轟洪鸿鴻宏烘",
    "hou": "后後候厚喉猴吼",
    "hu": "呼护護湖狐忽胡糊户戶互壶壺弧",
    "hua": "花话話画畫化华華划劃滑哗嘩",
    "huai": "怀懷坏壞徊淮",
    "huan": "换換还還欢歡幻环環缓緩唤喚患",
    "huang": "荒黄黃慌晃皇谎謊煌",
    "hui": "回会會灰挥揮悔辉輝毁毀绘繪汇匯",
    "hun": "魂混昏婚浑渾",
    "huo": "火活或获獲惑货貨祸禍伙夥",
    "ji": "记記寂季及极極几幾己寄迹跡激集击擊机機基急技既计計际際纪紀继繼祭鸡雞积積",
    "jia": "家加假架佳价價驾駕夹夾甲",
    "jian": "见見间間渐漸简簡坚堅肩剑劍剪件建健尖践踐减減鉴鑒检檢",
    "jiang": "将將江讲講降奖獎僵疆",
    "jiao": "交叫角脚腳教焦骄驕娇嬌胶膠浇澆搅攪",
    "jie": "界解节節结結接街借戒阶階皆捷洁潔姐",
    "jin": "今近尽盡金进進紧緊禁仅僅浸巾筋",
    "jing": "静靜境镜鏡惊驚经經景晶精京净淨竞競敬警井径徑",
    "jiong": "窘",
    "jiu": "就久旧舊酒救九究纠糾",
    "ju": "句局举舉聚具拒距剧劇居巨菊俱惧懼",
    "juan": "卷捲倦眷捐绢絹",
    "jue": "觉覺绝絕决決掘爵",
    "jun": "君军軍均俊骏駿",
    "ka": "卡咖",
    "kai": "开開凯凱慨",
    "kan": "看堪刊砍侃",
    "kang": "抗康慷",
    "kao": "靠考烤",
    "ke": "可刻颗顆客课課科渴壳殼克咳",
    "ken": "肯恳懇啃",
    "keng": "坑吭",
    "kong": "空恐控孔",
    "kou": "口扣叩",
    "ku": "哭苦枯酷库庫裤褲",
    "kua": "跨夸誇",
    "kuai": "快块塊",
    "kuan": "宽寬款",
    "kuang": "狂况況框旷曠矿礦",
    "kui": "愧亏虧窥窺溃潰",
    "kun": "困昆坤",
    "kuo": "阔闊扩擴括",
    "la": "啦拉落蜡蠟辣",
    "lai": "来來赖賴莱萊",
    "lan": "蓝藍懒懶烂爛拦攔栏欄览覽兰蘭揽攬",
    "lang": "浪朗狼廊郎",
    "lao": "老劳勞牢捞撈",
    "le": "了乐樂勒",
    "lei": "泪淚累雷蕾类類垒壘",
    "leng": "冷棱愣",
    "li": "离離里裡力理丽麗立历歷礼禮利粒黎璃励勵例隶隸",
    "lian": "恋戀连連脸臉怜憐莲蓮练練联聯链鏈",
    "liang": "亮凉涼两兩量良梁粮糧谅諒",
    "liao": "了聊辽遼疗療料寥",
    "lie": "烈裂列劣猎獵",
    "lin": "林临臨淋邻鄰鳞鱗凛凜",
    "ling": "灵靈零铃鈴令领領凌岭嶺另龄齡",
    "liu": "流留六柳溜刘劉",
    "long": "龙龍笼籠隆拢攏",
    "lou": "楼樓漏露陋",
    "lu": "路露录錄陆陸鹿炉爐绿綠旅",
    "lv": "绿綠旅律率滤濾虑慮履",
    "luan": "乱亂峦巒",
    "lue": "略掠",
    "lun": "轮輪论論伦倫",
    "luo": "落罗羅洛络絡裸",
    "ma": "吗嗎妈媽马馬麻骂罵嘛",
    "mai": "埋买買卖賣迈邁脉脈麦麥",
    "man": "满滿慢漫蔓瞒瞞蛮蠻",
    "mang": "茫忙盲芒莽",
    "mao": "猫貓毛冒貌帽矛贸貿茂",
    "me": "么麼",
    "mei": "没沒每美眉梅媒魅枚妹玫煤",
    "men": "们們门門闷悶",
    "meng": "梦夢蒙萌猛盟",
    "mi": "迷密秘弥彌觅覓蜜米谜謎",
    "mian": "面眠绵綿免勉缅緬",
    "miao": "秒渺妙描苗庙廟",
    "mie": "灭滅蔑",
    "min": "民敏悯憫抿",
    "ming": "明名命鸣鳴铭銘冥",
    "miu": "谬謬",
    "mo": "陌默模末磨莫墨魔抹摩膜漠沫",
    "mou": "某谋謀",
    "mu": "目木幕暮母慕牧墓",
    "na": "那哪拿纳納呐吶娜",
    "nai": "耐乃奈奶",
    "nan": "难難南男喃",
    "nang": "囊",
    "nao": "闹鬧脑腦恼惱",
    "ne": "呢呐吶",
    "nei": "内內",
    "nen": "嫩",
    "neng": "能",
    "ni": "你泥逆匿拟擬腻膩霓",
    "nian": "年念粘黏碾",
    "niang": "娘酿釀",
    "niao": "鸟鳥袅裊",
    "nie": "捏涅",
    "nin": "您",
    "ning": "宁寧凝拧擰",
    "niu": "牛扭纽紐",
    "nong": "浓濃弄农農",
    "nu": "怒努奴",
    "nv": "女",
    "nuan": "暖",
    "nue": "虐",
    "nuo": "诺諾挪懦",
    "o": "哦噢喔",
    "ou": "偶欧歐鸥鷗呕嘔",
    "pa": "怕爬趴帕",
    "pai": "拍排派徘牌",
    "pan": "盼攀盘盤判叛畔",
    "pang": "旁庞龐胖",
    "pao": "跑抛拋泡炮袍",
    "pei": "陪配佩赔賠培",
    "pen": "喷噴盆",
    "peng": "碰朋捧蓬棚膨",
    "pi": "疲披皮批匹辟闢劈",
    "pian": "片偏骗騙篇翩",
    "piao": "飘飄漂票",
    "pie": "撇瞥",
    "pin": "拼品贫貧频頻",
    "ping": "平凭憑屏瓶评評萍",
    "po": "破迫坡泼潑魄颇頗",
    "pou": "剖",
    "pu": "扑撲铺鋪普谱譜瀑朴樸",
    "qi": "起气氣期奇其七祈泣齐齊启啟企弃棄妻欺栖棲凄淒漆骑騎棋旗",
    "qia": "恰卡",
    "qian": "千前牵牽浅淺潜潛签簽欠迁遷谦謙铅鉛钱錢",
    "qiang": "强強墙牆枪槍抢搶腔",
    "qiao": "悄桥橋敲巧翘翹俏壳殼",
    "qie": "切且怯窃竊",
    "qin": "亲親琴侵勤钦欽禽寝寢",
    "qing": "情轻輕青清晴请請倾傾庆慶氢氫",
    "qiong": "穷窮穹琼瓊",
    "qiu": "秋求球囚丘",
    "qu": "去曲取驱驅趋趨区區屈渠",
    "quan": "全泉圈劝勸权權拳犬",
    "que": "却卻确確缺雀",
    "qun": "群裙",
    "ran": "然燃染",
    "rang": "让讓嚷",
    "rao": "绕繞扰擾饶饒",
    "re": "热熱惹",
    "ren": "人认認忍任仁刃韧韌",
    "reng": "仍扔",
    "ri": "日",
    "rong": "融容荣榮溶绒絨熔",
    "rou": "柔肉揉",
    "ru": "如入乳辱儒",
    "ruan": "软軟",
    "rui": "锐銳瑞蕊",
    "run": "润潤",
    "ruo": "若弱",
    "sa": "洒灑撒萨薩",
    "sai": "赛賽塞腮",
    "san": "散三伞傘",
    "sang": "丧喪桑嗓",
    "sao": "扫掃骚騷嫂",
    "se": "色涩澀瑟塞",
    "sen": "森",
    "sha": "沙傻杀殺纱紗刹剎",
    "shai": "晒曬筛篩",
    "shan": "山闪閃善扇衫删刪珊",
    "shang": "伤傷上赏賞商尚裳",
    "shao": "少烧燒稍梢哨",
    "she": "舍捨射设設涉社蛇摄攝",
    "shen": "身深神什甚申伸审審慎沈",
    "sheng": "声聲生升胜勝剩省圣聖盛",
    "shi": "是时時世失十使事始实實识識诗詩湿濕石示视視试試室市适適逝誓施释釋",
    "shou": "手受守收首瘦兽獸售寿壽授",
    "shu": "书書树樹数數属屬熟输輸舒束述疏殊舒竖豎",
    "shua": "刷耍",
    "shuai": "摔衰帅帥甩",
    "shuan": "栓",
    "shuang": "双雙霜爽",
    "shui": "水谁誰睡税稅",
    "shun": "瞬顺順",
    "shuo": "说說烁爍硕碩",
    "si": "思死似丝絲四私撕司寺斯肆",
    "song": "送松松颂頌诵誦",
    "sou": "搜",
    "su": "素诉訴速宿苏蘇俗肃肅塑",
    "suan": "算酸",
    "sui": "碎岁歲随隨虽雖遂穗",
    "sun": "损損孙孫",
    "suo": "所锁鎖缩縮索梭",
    "ta": "他她它踏塔塌",
    "tai": "太台臺态態抬泰胎",
    "tan": "叹歎谈談探弹彈贪貪滩灘坦坛壇炭",
    "tang": "躺淌糖汤湯堂唐",
    "tao": "逃涛濤陶桃讨討套",
    "te": "特",
    "teng": "疼腾騰藤",
    "ti": "体體提替题題梯踢啼涕",
    "tian": "天甜田填添",
    "tiao": "跳条條挑调調",
    "tie": "贴貼铁鐵",
    "ting": "听聽停庭挺厅廳亭",
    "tong": "痛同通童统統铜銅瞳桐",
    "tou": "头頭透偷投",
    "tu": "图圖途土突吐徒涂塗",
    "tuan": "团團",
    "tui": "推退褪腿",
    "tun": "吞褪屯",
    "tuo": "脱脫拖托妥拓",
    "wa": "哇瓦挖娃",
    "wai": "外歪",
    "wan": "晚万萬完弯彎玩挽宛顽頑碗湾灣",
    "wang": "忘望往网網王亡妄汪",
    "wei": "为為微唯未味围圍尾危伟偉委卫衛慰违違威维維喂蔚",
    "wen": "温溫问問闻聞文稳穩吻纹紋",
    "weng": "翁嗡",
    "wo": "我握窝窩卧臥",
    "wu": "无無雾霧舞物五午屋误誤悟乌烏污捂恶惡武务務",
    "xi": "喜息夕细細惜希西洗吸习習袭襲戏戲系係稀溪昔熄膝",
    "xia": "下夏霞峡峽瞎狭狹吓嚇",
    "xian": "先现現线線险險鲜鮮仙弦限显顯献獻闲閑陷羡羨纤纖",
    "xiang": "想向香响響像象相享乡鄉箱详詳降",
    "xiao": "笑小消晓曉萧蕭宵效销銷校嚣囂",
    "xie": "写寫些谢謝歇斜鞋协協携攜泄洩屑",
    "xin": "心新信欣辛薪",
    "xing": "星行醒幸形性兴興姓",
    "xiong": "胸兄雄凶",
    "xiu": "休羞修袖秀锈鏽",
    "xu": "许許虚虛续續需须須绪緒序叙敘",
    "xuan": "旋选選宣悬懸炫绚絢",
    "xue": "雪学學血穴削",
    "xun": "寻尋循讯訊迅训訓熏薰",
    "ya": "呀压壓哑啞芽牙雅崖押鸭鴨",
    "yan": "眼言烟煙颜顏沿延演严嚴艳豔掩岩炎燕验驗厌厭宴",
    "yang": "样樣阳陽仰洋养養扬揚央羊氧",
    "yao": "要遥遙摇搖耀药藥邀咬腰",
    "ye": "夜也叶葉野页頁业業爷爺液",
    "yi": "一已以意忆憶依遗遺移易异異疑翼艺藝义義仪儀亿億亦议議益医醫衣椅宜",
    "yin": "音因阴陰银銀引隐隱印吟饮飲殷",
    "ying": "影映迎应應英樱櫻莹瑩营營盈硬鹰鷹",
    "yo": "哟喲",
    "yong": "永用拥擁勇涌湧泳咏詠",
    "you": "有又由游遊优優忧憂幽友右诱誘幼油邮郵犹猶",
    "yu": "雨与與于於语語遇余餘愈欲羽宇玉育预預狱獄域鱼魚渔漁愉郁鬱",
    "yuan": "远遠愿願原圆圓缘緣元院园園源怨援渊淵",
    "yue": "月越约約悦悅跃躍阅閱乐樂",
    "yun": "云雲运運晕暈韵韻允孕",
    "za": "杂雜砸",
    "zai": "在再载載灾災栽仔",
    "zan": "赞讚暂暫咱",
    "zang": "葬脏髒藏",
    "zao": "早造噪燥糟遭枣棗",
    "ze": "则則责責择擇泽澤",
    "zei": "贼賊",
    "zen": "怎",
    "zeng": "曾增赠贈",
    "zha": "炸扎眨",
    "zhai": "摘窄债債宅",
    "zhan": "站展战戰绽綻占沾盏盞斩斬",
    "zhang": "张張长長掌章丈涨漲障账帳",
    "zhao": "照找着著朝招召兆沼",
    "zhe": "这這着著折遮哲者",
    "zhen": "真珍阵陣震镇鎮针針枕振",
    "zheng": "正争爭挣掙整证證政征症",
    "zhi": "只知之指至止直纸紙志枝值织織质質执執滞滯制置治致智挚摯",
    "zhong": "中终終重种種钟鐘众眾忠",
    "zhou": "周昼晝洲舟骤驟轴軸",
    "zhu": "住主注逐祝筑築烛燭柱珠助驻駐著竹",
    "zhua": "抓",
    "zhuan": "转轉专專砖磚撰",
    "zhuang": "装裝撞壮壯状狀庄莊妆妝",
    "zhui": "追坠墜缀綴",
    "zhun": "准準",
    "zhuo": "捉桌浊濁酌着著",
    "zi": "自字子紫姿资資滋咨仔",
    "zong": "总總纵縱踪蹤宗棕",
    "zou": "走奏骤驟",
    "zu": "足阻族组組祖租",
    "zuan": "钻鑽",
    "zui": "最醉罪嘴",
    "zun": "尊遵",
    "zuo": "做作坐左座昨",
}

ZH_CHAR_PINYIN: dict[str, str] = {}
for _py, _chars in _ZH_BY_PINYIN.items():
    for _ch in _chars:
        ZH_CHAR_PINYIN.setdefault(_ch, _py)


def zh_char_to_pinyin(ch: str) -> str:
    return ZH_CHAR_PINYIN.get(ch, "")


def romanize_chinese(text: str) -> str:
    """Convert Chinese text into clean space-separated Pinyin (leaving English words intact)."""
    if not text or not text.strip():
        return ""
    tokens = re.findall(r"[\u4E00-\u9FFF\u3400-\u4DBF]|[A-Za-z0-9'’\-]+", text)
    out: list[str] = []
    for tok in tokens:
        if len(tok) == 1 and _HAN_RE.fullmatch(tok):
            py = ZH_CHAR_PINYIN.get(tok, "")
            if py:
                out.append(py)
        else:
            out.append(tok)
    return " ".join(out)


# Pinyin -> acoustic Japanese hiragana mora proxy for Cross-Lingual CTC scoring
_PY_INITIAL_ROW: dict[str, tuple[str, str, str, str, str]] = {
    "": ("あ", "い", "う", "え", "お"),
    "b": ("ば", "び", "ぶ", "べ", "ぼ"),
    "p": ("ぱ", "ぴ", "ぷ", "ぺ", "ぽ"),
    "m": ("ま", "み", "む", "め", "も"),
    "f": ("ふぁ", "ふぃ", "ふ", "ふぇ", "ふぉ"),
    "d": ("だ", "じ", "づ", "で", "ど"),
    "t": ("た", "ち", "つ", "て", "と"),
    "n": ("な", "に", "ぬ", "ね", "の"),
    "l": ("ら", "り", "る", "れ", "ろ"),
    "g": ("が", "ぎ", "ぐ", "げ", "ご"),
    "k": ("か", "き", "く", "け", "こ"),
    "h": ("は", "ひ", "ふ", "へ", "ほ"),
    "j": ("じゃ", "じ", "じゅ", "じぇ", "じょ"),
    "q": ("ちゃ", "ち", "ちゅ", "ちぇ", "ちょ"),
    "x": ("しゃ", "し", "しゅ", "しぇ", "しょ"),
    "zh": ("じゃ", "じ", "じゅ", "じぇ", "じょ"),
    "ch": ("ちゃ", "ち", "ちゅ", "ちぇ", "ちょ"),
    "sh": ("しゃ", "し", "しゅ", "しぇ", "しょ"),
    "r": ("ら", "り", "る", "れ", "ろ"),
    "z": ("ざ", "じ", "ず", "ぜ", "ぞ"),
    "c": ("つぁ", "ち", "つ", "つぇ", "つぉ"),
    "s": ("さ", "し", "す", "せ", "そ"),
    "y": ("や", "い", "ゆ", "え", "よ"),
    "w": ("わ", "い", "う", "え", "お"),
}


def pinyin_to_ctc_morae(py: str) -> str:
    py = (py or "").strip().lower()
    if not py:
        return ""
    init = ""
    for cand in ("zh", "ch", "sh"):
        if py.startswith(cand):
            init = cand
            break
    if not init and py[0] in _PY_INITIAL_ROW:
        init = py[0]
    final = py[len(init) :]
    row = _PY_INITIAL_ROW.get(init, _PY_INITIAL_ROW[""])
    if not final:
        return row[2]
    # Pick dominant vowel class (a=0, i=1, u=2, e=3, o=4)
    if "a" in final:
        v = 0
    elif "o" in final:
        v = 4
    elif "e" in final:
        v = 3
    elif "u" in final or "v" in final:
        v = 2
    else:
        v = 1
    out = row[v]
    if final.endswith(("ai", "ei")):
        out += "い"
    elif final.endswith(("ao", "ou")):
        out += "う"
    elif final.endswith(("ng", "n")):
        out += "ん"
    return out


# ---------------------------------------------------------------------------
# English Word / Syllable Tokenizer & Acoustic G2P Proxy
# ---------------------------------------------------------------------------

_EN_COMMON_MORAE: dict[str, str] = {
    "i": "あい", "you": "ゆー", "we": "うぃー", "me": "みー", "my": "まい", "your": "ゆあ",
    "the": "ざ", "a": "あ", "an": "あん", "to": "とぅ", "of": "おぶ", "in": "いん", "on": "おん",
    "and": "あんど", "or": "おあ", "but": "ばっと", "for": "ふぉー", "with": "うぃず", "from": "ふろむ",
    "is": "いず", "are": "あー", "was": "わす", "be": "びー", "been": "びーん", "have": "はぶ", "has": "はず",
    "do": "どぅ", "don't": "どんと", "can": "きゃん", "can't": "きゃんと", "will": "うぃる", "won't": "うぉんと",
    "love": "らぶ", "heart": "はーと", "night": "ないと", "light": "らいと", "sky": "すかい",
    "star": "すたー", "stars": "すたーず", "dream": "どりーむ", "dreams": "どりーむず",
    "time": "たいむ", "life": "らいふ", "world": "わーるど", "baby": "べいびー", "yeah": "いえー",
    "oh": "おー", "no": "のー", "know": "のー", "now": "なう", "go": "ごー", "so": "そー",
    "never": "ねばー", "ever": "えばー", "forever": "ふぉえばー", "always": "おーるうぇいず",
    "away": "あうぇい", "stay": "すてい", "day": "でい", "way": "うぇい", "say": "せい",
    "feel": "ふぃーる", "fall": "ふぉーる", "all": "おーる", "call": "こーる", "hold": "ほーるど",
    "eyes": "あいず", "mind": "まいんど", "find": "ふぁいんど", "shine": "しゃいん", "fly": "ふらい",
    "high": "はい", "cry": "くらい", "goodbye": "ぐっばい", "hello": "はろー", "tonight": "とぅないと",
    "together": "とぅげざー", "beautiful": "びゅーてぃふる", "memory": "めもりー", "memories": "めもりーず",
    "song": "そんぐ", "sing": "しんぐ", "dance": "だんす", "fire": "ふぁいあ", "rain": "れいん",
    "wind": "うぃんど", "moon": "むーん", "sun": "さん", "home": "ほーむ", "alone": "あろーん",
    "one": "わん", "two": "とぅー", "three": "すりー", "more": "もあ", "here": "ひあ", "there": "ぜあ",
    "where": "うぇあ", "when": "うぇん", "what": "わっと", "why": "わい", "who": "ふー", "how": "はう",
    "just": "じゃすと", "like": "らいく", "make": "めいく", "take": "ていく", "break": "ぶれいく",
    "let": "れっと", "get": "げっと", "see": "しー", "free": "ふりー", "true": "とぅるー", "blue": "ぶるー",
}

_EN_CONSONANT_ROW: dict[str, tuple[str, str, str, str, str]] = {
    "b": ("ば", "び", "ぶ", "べ", "ぼ"),
    "c": ("か", "し", "く", "せ", "こ"),
    "d": ("だ", "じ", "どぅ", "で", "ど"),
    "f": ("ふぁ", "ふぃ", "ふ", "ふぇ", "ふぉ"),
    "g": ("が", "ぎ", "ぐ", "げ", "ご"),
    "h": ("は", "ひ", "ふ", "へ", "ほ"),
    "j": ("じゃ", "じ", "じゅ", "じぇ", "じょ"),
    "k": ("か", "き", "く", "け", "こ"),
    "l": ("ら", "り", "る", "れ", "ろ"),
    "m": ("ま", "み", "む", "め", "も"),
    "n": ("な", "に", "ぬ", "ね", "の"),
    "p": ("ぱ", "ぴ", "ぷ", "ぺ", "ぽ"),
    "q": ("くぁ", "くぃ", "く", "くぇ", "くぉ"),
    "r": ("ら", "り", "る", "れ", "ろ"),
    "s": ("さ", "し", "す", "せ", "そ"),
    "t": ("た", "ち", "つ", "て", "と"),
    "v": ("ば", "び", "ぶ", "べ", "ぼ"),
    "w": ("わ", "うぃ", "う", "うぇ", "うぉ"),
    "x": ("くさ", "くし", "くす", "くせ", "くそ"),
    "y": ("や", "い", "ゆ", "え", "よ"),
    "z": ("ざ", "じ", "ず", "ぜ", "ぞ"),
    "sh": ("しゃ", "し", "しゅ", "しぇ", "しょ"),
    "ch": ("ちゃ", "ち", "ちゅ", "ちぇ", "ちょ"),
    "th": ("ざ", "じ", "ず", "ぜ", "ぞ"),
    "ph": ("ふぁ", "ふぃ", "ふ", "ふぇ", "ふぉ"),
}


def split_english_syllables(word: str) -> list[str]:
    """Rule-based English syllable splitter for karaoke timing (e.g. 'forever' -> ['for', 'ev', 'er'])."""
    if len(word) <= 3 or not re.search(r"[AEIOUYaeiouy]", word):
        return [word]
    low = word.lower()
    # Find vowel nuclei (ignore silent trailing 'e' when another vowel precedes it)
    nuclei = [m.span() for m in re.finditer(r"[aeiouy]+", low)]
    if len(nuclei) > 1 and low.endswith("e") and not low.endswith(("le", "ee", "ye", "oe")):
        if nuclei[-1] == (len(low) - 1, len(low)):
            nuclei.pop()
    if len(nuclei) <= 1:
        return [word]

    cuts: list[int] = [0]
    for (_, e0), (s1, _) in zip(nuclei, nuclei[1:]):
        gap = s1 - e0
        if gap <= 0:
            cuts.append(s1)
        elif gap == 1:
            cuts.append(e0)
        else:
            # Keep common onset digraphs together on the right syllable
            pair = low[s1 - 2 : s1]
            if pair in ("ch", "sh", "th", "ph", "wh", "tr", "dr", "br", "cr", "fr", "gr", "pr", "bl", "cl", "fl", "gl", "pl", "st", "sp", "sk"):
                cuts.append(s1 - 2)
            else:
                cuts.append(e0 + gap // 2)
    cuts.append(len(word))
    parts = [word[a:b] for a, b in zip(cuts, cuts[1:]) if b > a]
    return parts or [word]


def english_to_ctc_morae(word: str) -> str:
    """Convert an English word or syllable into approximate acoustic hiragana morae for CTC scoring."""
    clean = re.sub(r"[^a-z']", "", (word or "").lower())
    if not clean:
        return ""
    if clean in _EN_COMMON_MORAE:
        return _EN_COMMON_MORAE[clean]
    # Remove apostrophe for phonetic fallback
    clean = clean.replace("'", "")
    out: list[str] = []
    i = 0
    n = len(clean)
    vowels = "aeiouy"
    while i < n:
        ch = clean[i]
        # Digraph consonant
        cons = ""
        if i + 1 < n and clean[i : i + 2] in ("sh", "ch", "th", "ph"):
            cons = clean[i : i + 2]
            i += 2
        elif ch not in vowels:
            cons = ch
            i += 1
        # Check following vowel cluster
        v_start = i
        while i < n and clean[i] in vowels:
            i += 1
        v_cluster = clean[v_start:i]
        # Skip silent trailing 'e'
        if not cons and v_cluster == "e" and i == n and out:
            continue
        if v_cluster:
            if v_cluster.startswith(("ee", "ea", "ie", "i")):
                v_idx = 1
            elif v_cluster.startswith(("oo", "ou", "u")):
                v_idx = 2
            elif v_cluster.startswith(("o", "au", "aw")):
                v_idx = 4
            elif v_cluster.startswith(("e", "ei")):
                v_idx = 3
            else:
                v_idx = 0
            if cons and cons in _EN_CONSONANT_ROW:
                out.append(_EN_CONSONANT_ROW[cons][v_idx])
            else:
                out.append(("あ", "い", "う", "え", "お")[v_idx])
            if len(v_cluster) >= 2 and v_cluster in ("ee", "oo", "ea", "au", "aw"):
                out.append("ー")
            elif v_cluster in ("ai", "ay", "ey", "ei", "oy", "oi"):
                out.append("い")
            elif v_cluster in ("ou", "ow"):
                out.append("う")
        elif cons:
            if cons in ("n", "m"):
                out.append("ん")
            elif cons in ("l", "r"):
                out.append("る")
            elif cons in ("s", "z", "sh"):
                out.append("す")
            elif cons in ("t", "d", "k", "p", "b", "g"):
                out.append("っ")
            elif cons in _EN_CONSONANT_ROW:
                out.append(_EN_CONSONANT_ROW[cons][2])
    return "".join(out) or "あ"


def estimate_syllable_weight(text: str, lang: str, reading: str = "") -> float:
    """Duration weight for a token (used for even distribution & acoustic DP priors)."""
    if not text or text.isspace():
        return 0.25
    if len(text) == 1 and unicodedata.category(text)[0] in ("P", "S"):
        return 0.2
    if lang == "en" or _LATIN_RE.search(text):
        syls = split_english_syllables(text)
        return max(0.8, float(len(syls)) * 1.15)
    if lang == "ko":
        return max(0.8, float(len(reading or text)))
    if lang == "zh":
        return max(0.8, float(len(text)))
    # Japanese mora weight
    return max(0.5, float(len(reading)) if reading else float(len(text)))


def tokenize_plain_line(
    plain_line: str,
    lang: str = "auto",
    *,
    en_unit: str = "word",
    hanja_overrides: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Tokenize an untimed plain lyric line into [(surface_token, reading_hint), ...] cleanly per language.
    - Japanese: char-level (same as existing auto_timing)
    - Korean: char-level for Hangul & Hanja (with Hangul reading attached to Hanja!), word/syllable for English runs
    - Chinese: char-level for Hanzi (with Pinyin hint), word/syllable for English runs
    - English: word-level (or syllable-level when en_unit='syllable'), preserving spaces & punctuation
    """
    eff_lang = detect_line_language(plain_line, lang if lang != "auto" else detect_language(plain_line))

    # Pre-resolve Korean Hanja character-by-character Hangul map if Korean
    ko_hanja_char_map: dict[int, str] = {}
    if eff_lang == "ko" and korean_lang.has_hanja(plain_line):
        for s, e, surf, rd in korean_lang.extract_hanja_ruby_spans(plain_line, overrides=hanja_overrides):
            if rd and len(rd) == len(surf):
                for off, h_ch in enumerate(rd):
                    ko_hanja_char_map[s + off] = h_ch
            elif rd:
                ko_hanja_char_map[s] = rd

    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(plain_line)
    while i < n:
        # Group English word runs whenever language is en/ko/zh (or mixed English inside any song)
        m_en = _EN_WORD_RE.match(plain_line, i)
        if m_en and (eff_lang in ("en", "ko", "zh") or len(m_en.group(0)) >= 2):
            word = m_en.group(0)
            if en_unit == "syllable":
                for syl in split_english_syllables(word):
                    tokens.append((syl, ""))
            else:
                tokens.append((word, ""))
            i = m_en.end()
            continue

        ch = plain_line[i]
        if eff_lang == "ko":
            if i in ko_hanja_char_map:
                tokens.append((ch, ko_hanja_char_map[i]))
            elif korean_lang.is_hangul_syllable(ch):
                tokens.append((ch, ch))
            else:
                tokens.append((ch, ""))
        elif eff_lang == "zh":
            py = zh_char_to_pinyin(ch) if _HAN_RE.fullmatch(ch) else ""
            tokens.append((ch, py))
        else:
            # Japanese / fallback char-level
            tokens.append((ch, ""))
        i += 1
    return tokens


# ---------------------------------------------------------------------------
# Acoustic Feature Extraction (50fps STFT Spectral Flux + Vocal Activity)
# ---------------------------------------------------------------------------

def extract_acoustic_features(samples: np.ndarray, sr: int = 16000, hop: int = 320) -> dict[str, np.ndarray]:
    """Extract 50fps (20ms) RMS, smooth vocal activity probability (VAD), and spectral flux onset envelope."""
    n_samples = len(samples)
    if n_samples < hop:
        z = np.zeros(1, dtype=np.float32)
        return {"rms": z, "vad": z, "onset": z, "times": z}

    n_fft = 512
    n_frames = max(1, (n_samples - n_fft) // hop + 1)
    # Vectorized framing
    idx = np.arange(n_fft)[None, :] + (np.arange(n_frames) * hop)[:, None]
    idx = np.clip(idx, 0, n_samples - 1)
    win = np.hanning(n_fft).astype(np.float32)
    frames = samples[idx].astype(np.float32) * win[None, :]

    spec = np.abs(np.fft.rfft(frames, axis=1))
    # Focus vocal band (120 Hz .. 4500 Hz -> bins 4..144 @ 16kHz/512)
    vocal_spec = np.log1p(spec[:, 4:145] * 10.0)

    # Positive spectral flux onset strength
    diff = np.maximum(0.0, np.diff(vocal_spec, axis=0, prepend=vocal_spec[:1]))
    onset = diff.mean(axis=1)
    omax = float(np.percentile(onset, 99)) if len(onset) > 10 else float(onset.max() + 1e-6)
    onset = np.clip(onset / max(1e-6, omax), 0.0, 1.5).astype(np.float32)

    # Vocal band RMS energy
    vocal_energy = np.sqrt((spec[:, 4:145] ** 2).mean(axis=1) + 1e-10)
    # Smooth RMS over ~100ms (5 frames)
    kernel = np.ones(5, dtype=np.float32) / 5.0
    smooth_e = np.convolve(vocal_energy, kernel, mode="same")
    noise_floor = float(np.percentile(smooth_e, 15))
    voice_ref = float(np.percentile(smooth_e, 85))
    denom = max(1e-5, voice_ref - noise_floor)
    vad = np.clip((smooth_e - noise_floor) / denom, 0.0, 1.0).astype(np.float32)
    # Soft sigmoid-like shaping for clean silence vs singing separation
    vad = (vad ** 0.7).astype(np.float32)

    times = ((np.arange(n_frames, dtype=np.float32) * hop) + n_fft * 0.5) / float(sr)
    return {"rms": smooth_e.astype(np.float32), "vad": vad, "onset": onset, "times": times}


# ---------------------------------------------------------------------------
# Soft Cross-Lingual CTC Frame Posterior Extraction & Vectorized Viterbi DP
# ---------------------------------------------------------------------------

# Vowel-family equivalence groups in kaiwa-kana-ctc vocab for cross-lingual soft scoring
_VOWEL_GROUPS: dict[str, str] = {
    "a": "ぁあかがさざただなはばぱまゃやらわー",
    "i": "ぃいきぎしじちぢにひびぴみりー",
    "u": "ぅうくぐすずつづぬふぶぷむゅゆるゔー",
    "e": "ぇえけげせぜてでねへべぺめれー",
    "o": "ぉおこごそぞとどのほぼぽもょよろをー",
    "n": "んむぬのなにね",
    "q": "っくつぷぶどと",
}
_CHAR_TO_VGROUP: dict[str, str] = {}
for _vg, _chars in _VOWEL_GROUPS.items():
    for _c in _chars:
        _CHAR_TO_VGROUP.setdefault(_c, _vg)


def _extract_ctc_log_probs(
    samples: np.ndarray,
    progress: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[np.ndarray, dict[str, int], float] | None:
    """Extract frame-level log-softmax probabilities (T x V) from bundled kaiwa-kana-ctc ONNX if available."""
    if cancelled is not None and cancelled():
        raise InterruptedError("已取消自动打轴")
    if not all(model_kit.ready(n) for n in (model_kit.KANA, model_kit.VOCAB)):
        return None
    import ort_backend

    ort = ort_backend.runtime()
    vocab: dict[str, int] = json.loads((model_kit.FOLDER / model_kit.VOCAB).read_text("utf-8"))
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(4, os.cpu_count() or 1)
    session = ort.InferenceSession(
        str(model_kit.FOLDER / model_kit.KANA),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    in_name = session.get_inputs()[0].name

    sr = 16000
    chunk_len = sr * 11
    pad = sr * 1
    chunks_lp: list[np.ndarray] = []
    frame_sec_est = 0.02

    total_len = len(samples)
    for start in range(0, total_len, chunk_len):
        if cancelled is not None and cancelled():
            raise InterruptedError("已取消自动打轴")
        end = min(total_len, start + chunk_len)
        a = max(0, start - pad)
        b = min(total_len, end + pad)
        if progress is not None:
            pct = 12 + int(56 * start / max(1, total_len))
            progress(pct, f"正在提取跨语种声学特征 {start / sr:.0f} / {total_len / sr:.0f} 秒…")
        clip = samples[a:b]
        if len(clip) < 4000:
            continue
        std = float(clip.std())
        if std < 1e-5:
            est_n = max(1, int(round((end - start) / 320)))
            blank_lp = np.full((est_n, len(vocab)), -8.0, dtype=np.float32)
            blank_lp[:, 0] = -0.01
            chunks_lp.append(blank_lp)
            continue
        x = ((clip - clip.mean()) / (std + 1e-7)).astype(np.float32)
        logits = session.run(None, {in_name: x[None, :]})[0][0]
        # Stable log-softmax
        m = logits.max(axis=1, keepdims=True)
        lp = logits - m - np.log(np.exp(logits - m).sum(axis=1, keepdims=True))
        n_frames = lp.shape[0]
        frame_sec_est = (len(clip) / float(sr)) / max(1, n_frames)
        # Trim overlap margins cleanly
        f0 = int(round((start - a) / float(sr) / frame_sec_est))
        f1 = int(round((end - a) / float(sr) / frame_sec_est))
        f0 = max(0, min(n_frames - 1, f0))
        f1 = max(f0 + 1, min(n_frames, f1))
        chunks_lp.append(lp[f0:f1].astype(np.float32))

    if not chunks_lp:
        return None
    full_lp = np.concatenate(chunks_lp, axis=0)
    actual_frame_sec = (total_len / float(sr)) / max(1, full_lp.shape[0])
    return full_lp, vocab, actual_frame_sec


def _build_token_emission_scores(
    token_morae: list[str],
    token_weights: list[float],
    log_probs: np.ndarray | None,
    vocab: dict[str, int] | None,
    vad: np.ndarray,
    onset: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Build per-frame emission log-likelihoods (T x N_tokens) and blank/silence score (T,).
    Combines soft cross-lingual CTC posteriors (when available) with vocal VAD & onset energy.
    """
    T = len(vad)
    N = len(token_morae)
    emit = np.zeros((T, N), dtype=np.float32)

    # Resample CTC log_probs to match acoustic feature frame grid T if needed
    lp_aligned: np.ndarray | None = None
    if log_probs is not None and vocab is not None and len(log_probs) > 0:
        if len(log_probs) == T:
            lp_aligned = log_probs
        else:
            src_idx = np.clip(np.round(np.linspace(0, len(log_probs) - 1, T)).astype(np.int32), 0, len(log_probs) - 1)
            lp_aligned = log_probs[src_idx]

    # Blank / inter-syllable silence score favors low VAD + high CTC blank posterior
    vad_clipped = np.clip(vad, 0.02, 0.98)
    blank_score = np.log(1.0 - vad_clipped + 0.05).astype(np.float32)
    sing_score = np.log(vad_clipped + 0.05).astype(np.float32)

    if lp_aligned is not None and vocab is not None:
        blank_id = vocab.get("[PAD]", 0)
        ctc_blank = np.clip(lp_aligned[:, blank_id], -6.0, 0.0)
        blank_score = 0.65 * blank_score + 0.35 * ctc_blank

        # Precompute vowel-group soft log-probabilities (T,)
        vgroup_lp: dict[str, np.ndarray] = {}
        for vg, chars in _VOWEL_GROUPS.items():
            ids = [vocab[c] for c in chars if c in vocab]
            if ids:
                sub = lp_aligned[:, ids]
                m = sub.max(axis=1)
                vgroup_lp[vg] = np.clip(m + np.log(np.exp(sub - m[:, None]).sum(axis=1)), -6.0, 0.0).astype(np.float32)

        for k, morae in enumerate(token_morae):
            if not morae:
                emit[:, k] = sing_score
                continue
            exact_ids = sorted({vocab[c] for c in morae if c in vocab})
            vgs = sorted({_CHAR_TO_VGROUP[c] for c in morae if c in _CHAR_TO_VGROUP})
            if exact_ids:
                sub = lp_aligned[:, exact_ids]
                m = sub.max(axis=1)
                ex_lp = np.clip(m + np.log(np.exp(sub - m[:, None]).sum(axis=1)), -6.0, 0.0)
            else:
                ex_lp = np.full(T, -3.5, dtype=np.float32)
            if vgs:
                vg_stack = np.stack([vgroup_lp[g] for g in vgs if g in vgroup_lp], axis=1)
                vg_lp = vg_stack.max(axis=1)
            else:
                vg_lp = ex_lp
            # Blend exact mora + vowel-family soft match + vocal activity
            ctc_score = 0.45 * ex_lp + 0.55 * vg_lp
            emit[:, k] = 0.55 * sing_score + 0.45 * ctc_score
    else:
        # Pure acoustic VAD fallback (no ONNX model needed!)
        for k in range(N):
            emit[:, k] = sing_score

    return emit, blank_score


def _viterbi_align_window(
    emit: np.ndarray,
    blank_score: np.ndarray,
    onset: np.ndarray,
    weights: np.ndarray,
    t0: int,
    t1: int,
) -> list[tuple[int, int, float]]:
    """Fast vectorized NumPy monotonic Viterbi forced alignment of N tokens onto frames [t0, t1).
    Uses alternating states [blank_0, tok_0, blank_1, tok_1, ..., tok_{N-1}, blank_N].
    Returns [(start_frame, end_frame, confidence), ...] in global frame indices.
    """
    N = emit.shape[1]
    L = t1 - t0
    if N == 0:
        return []
    if L <= N:
        # Ultra-short window: distribute proportionally by weight
        w_sum = float(weights.sum()) or float(N)
        cum = np.concatenate(([0.0], np.cumsum(weights) / w_sum))
        res: list[tuple[int, int, float]] = []
        for k in range(N):
            fs = t0 + int(round(cum[k] * max(1, L)))
            fe = max(fs + 1, t0 + int(round(cum[k + 1] * max(1, L))))
            res.append((fs, fe, 0.38))
        return res

    S = 2 * N + 1  # even = blank, odd = token
    win_emit = emit[t0:t1]        # (L, N)
    win_blank = blank_score[t0:t1]  # (L,)
    win_onset = onset[t0:t1]      # (L,)

    # Expected relative center prior keeps alignment from collapsing all tokens to start/end
    w_sum = float(weights.sum()) or float(N)
    w_centers = (np.cumsum(weights) - 0.5 * weights) / w_sum  # (N,) in [0, 1]
    t_frac = np.linspace(0.0, 1.0, L, dtype=np.float32)       # (L,)

    # Build full state emission table (L, S)
    state_emit = np.empty((L, S), dtype=np.float32)
    state_emit[:, 0::2] = win_blank[:, None] - 0.15
    # Mild position prior (weight 0.55) prevents drift while letting acoustic cues dominate
    pos_pen = -0.55 * ((t_frac[:, None] - w_centers[None, :]) ** 2) * max(1.0, N * 0.35)
    state_emit[:, 1::2] = win_emit + pos_pen

    # Vectorized forward DP with backpointers: 0 = stay, 1 = step +1, 2 = step +2 (skip inter-token blank)
    NEG = -1e9
    dp = np.full(S, NEG, dtype=np.float32)
    dp[0] = state_emit[0, 0]
    dp[1] = state_emit[0, 1]
    bp = np.zeros((L, S), dtype=np.uint8)

    # Transition rewards/penalties
    stay_pen = np.zeros(S, dtype=np.float32)
    # Slight penalty for staying in interior blanks so tokens don't leave huge false silences
    stay_pen[2:-1:2] = -0.06
    step1_pen = np.full(S, -0.08, dtype=np.float32)
    step2_pen = np.full(S, -0.04, dtype=np.float32)  # token -> next token directly

    odd_idx = np.arange(1, S, 2)

    for t in range(1, L):
        prev = dp
        cand0 = prev + stay_pen
        cand1 = np.full(S, NEG, dtype=np.float32)
        cand1[1:] = prev[:-1] + step1_pen[1:]
        # Reward entering a new token state on strong spectral onset!
        onset_bonus = float(win_onset[t]) * 0.85
        cand1[odd_idx] += onset_bonus

        cand2 = np.full(S, NEG, dtype=np.float32)
        # Allow skipping blank between adjacent tokens (odd -> next odd)
        if S >= 4:
            cand2[3::2] = prev[1:-2:2] + step2_pen[3::2] + onset_bonus

        best = cand0
        choice = np.zeros(S, dtype=np.uint8)

        m1 = cand1 > best
        best = np.where(m1, cand1, best)
        choice = np.where(m1, 1, choice)

        m2 = cand2 > best
        best = np.where(m2, cand2, best)
        choice = np.where(m2, 2, choice)

        dp = best + state_emit[t]
        bp[t] = choice

    # Backtrack from final token or trailing blank
    cur_s = S - 1 if dp[S - 1] >= dp[S - 2] else S - 2
    path = np.empty(L, dtype=np.int32)
    for t in range(L - 1, -1, -1):
        path[t] = cur_s
        step = int(bp[t, cur_s])
        cur_s = max(0, cur_s - step)

    # Extract [start, end] frame span and confidence per token
    results: list[tuple[int, int, float]] = []
    for k in range(N):
        st_id = 2 * k + 1
        hits = np.where(path == st_id)[0]
        if len(hits) > 0:
            fs = int(hits[0])
            fe = int(hits[-1]) + 1
            mean_e = float(win_emit[fs:fe, k].mean())
            # Calibrate log-prob [-4.0 .. -0.3] -> confidence [0.35 .. 0.92]
            conf = round(float(np.clip(0.95 + mean_e * 0.16, 0.32, 0.92)), 3)
            results.append((t0 + fs, t0 + fe, conf))
        else:
            results.append((-1, -1, 0.35))

    # Interpolate any token that got 0 frames cleanly between neighbors
    for k in range(N):
        if results[k][0] >= 0:
            continue
        prev_e = next((results[j][1] for j in range(k - 1, -1, -1) if results[j][0] >= 0), t0)
        next_s = next((results[j][0] for j in range(k + 1, N) if results[j][0] >= 0), t1)
        fs = min(next_s, prev_e)
        fe = max(fs + 1, min(t1, next_s))
        results[k] = (fs, fe, 0.35)
    return results


def _token_to_ctc_morae(text: str, reading: str, lang: str) -> str:
    if not text or text.isspace():
        return ""
    if lang == "ko":
        return korean_lang.hangul_to_ctc_morae(reading or text)
    if lang == "zh":
        py = reading or "".join(zh_char_to_pinyin(c) for c in text if _HAN_RE.fullmatch(c))
        if py:
            return pinyin_to_ctc_morae(py)
        if _LATIN_RE.search(text):
            return english_to_ctc_morae(text)
        return ""
    if lang == "en" or _LATIN_RE.search(text):
        return english_to_ctc_morae(text)
    # Japanese fallback
    h = readings._hiragana(reading or text)
    return h if readings.KANA.fullmatch(h) else readings._fallback(text)


def align_multilang(
    doc: Any,
    audio_path: str | Path,
    *,
    lang: str = "auto",
    en_unit: str = "word",
    snap_onsets: bool = True,
    progress: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    """Offline multilingual character/word-level forced alignment supporting ja / zh / en / ko / auto."""
    import auto_timing as at

    def rep(pct: int, msg: str) -> None:
        if progress is not None:
            progress(int(pct), msg)

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("已取消自动打轴")

    check_cancel()
    if isinstance(doc, str):
        raw_text = doc
        eff_lang = detect_language(raw_text) if lang == "auto" else lang
        doc = at.parse_lrc_document(raw_text, lang=eff_lang, en_unit=en_unit)
    else:
        doc = doc.clone()
        sample_txt = "\n".join(ln.plain for ln in doc.lines)
        eff_lang = detect_language(sample_txt) if lang == "auto" else lang

    # Japanese pure mode uses the proven kaiwa-kana-ctc pipeline when bundled model exists
    if eff_lang == "ja" and all(model_kit.ready(n) for n in (model_kit.KANA, model_kit.VOCAB)):
        return at.auto_align_ctc(doc, audio_path, progress=progress, cancelled=cancelled)

    # Ensure untimed / multi-char lines are tokenized properly for zh/en/ko
    hanja_overrides: dict[str, str] = {}
    if eff_lang == "ko":
        # Collect @Ruby rules already present in trailing_rules
        for rline in doc.trailing_rules:
            m = lyrics.RUBY.match(rline)
            if m:
                fields = m[2].split(",")
                if len(fields) >= 2 and fields[0] and fields[1]:
                    hanja_overrides[fields[0]] = fields[1]

    for ln in doc.lines:
        line_lang = detect_line_language(ln.plain, eff_lang)
        # Re-tokenize untimed lines (or char-split English runs) into clean language tokens
        if not any(t.start is not None for t in ln.tokens) or (
            line_lang == "en" and all(len(t.text) == 1 for t in ln.tokens) and len(ln.plain) > 3
        ):
            tok_pairs = tokenize_plain_line(ln.plain, line_lang, en_unit=en_unit, hanja_overrides=hanja_overrides)
            ln.tokens = [at.TimedToken(text=s, start=None, end=None, kana=rd, confidence=0.0) for s, rd in tok_pairs]
        elif line_lang == "ko":
            # Fill missing Hangul readings on Hanja tokens so capsules display Hangul ruby
            for s_i, e_i, surf, rd in korean_lang.extract_hanja_ruby_spans(ln.plain, overrides=hanja_overrides):
                if rd:
                    pos = 0
                    for tok in ln.tokens:
                        t_end = pos + len(tok.text)
                        if pos >= s_i and t_end <= e_i and not tok.kana:
                            off = pos - s_i
                            if len(rd) == len(surf) and off < len(rd):
                                tok.kana = rd[off : off + len(tok.text)]
                            elif off == 0:
                                tok.kana = rd
                        pos = t_end

    check_cancel()
    rep(3, f"正在解码音频（语种：{LANG_LABELS.get(eff_lang, eff_lang)}）…")
    samples = singing.decode(audio_path)
    check_cancel()
    sr = 16000
    dur_sec = len(samples) / float(sr)
    doc.duration_sec = round(dur_sec, 3)

    rep(8, "正在提取声学起音与人声活跃包络…")
    feats = extract_acoustic_features(samples, sr=sr, hop=320)
    check_cancel()
    vad = feats["vad"]
    onset = feats["onset"]
    times = feats["times"]
    n_frames = len(vad)
    frame_sec = 320.0 / float(sr)

    ctc_pack = _extract_ctc_log_probs(samples, progress=rep, cancelled=cancelled)
    check_cancel()
    log_probs = ctc_pack[0] if ctc_pack is not None else None
    vocab = ctc_pack[1] if ctc_pack is not None else None

    rep(72, "正在执行多语种强制对齐（Viterbi DP）…")

    # Separate credit lines vs active singing lines
    singing_line_indices: list[int] = []
    for li, ln in enumerate(doc.lines):
        if not ln.tokens:
            continue
        if lyrics.CREDIT.match(ln.plain.strip()) or re.search(r"\bCV[.：: ]", ln.plain, re.I):
            continue
        singing_line_indices.append(li)

    if not singing_line_indices:
        raise ValueError("歌词中没有可用于自动对齐的有效歌词行。")

    # Check if document has usable line-level anchors (>= 50% of singing lines anchored)
    anchored_count = sum(1 for li in singing_line_indices if doc.lines[li].anchor_start is not None)
    use_anchored = anchored_count >= max(1, len(singing_line_indices) // 2)

    if use_anchored:
        for pos_i, li in enumerate(singing_line_indices):
            check_cancel()
            ln = doc.lines[li]
            line_lang = detect_line_language(ln.plain, eff_lang)
            sing_idx = [ti for ti, t in enumerate(ln.tokens) if not at._is_non_singing_char(t.text)]
            if not sing_idx:
                continue
            s_sec = ln.anchor_start
            if s_sec is None:
                prev_e = doc.lines[singing_line_indices[pos_i - 1]].end_sec if pos_i > 0 else 0.0
                s_sec = (prev_e or 0.0) + 0.1
            e_sec = ln.anchor_end
            if e_sec is None or e_sec <= s_sec:
                nxt_s = (
                    doc.lines[singing_line_indices[pos_i + 1]].anchor_start
                    if pos_i + 1 < len(singing_line_indices)
                    else None
                )
                e_sec = nxt_s if (nxt_s is not None and nxt_s > s_sec) else min(dur_sec, s_sec + max(1.5, len(sing_idx) * 0.28))

            # Window bounds with safe margin, never crossing neighbor lines
            prev_bound = doc.lines[singing_line_indices[pos_i - 1]].end_sec if pos_i > 0 else 0.0
            nxt_bound = (
                doc.lines[singing_line_indices[pos_i + 1]].anchor_start
                if pos_i + 1 < len(singing_line_indices)
                else dur_sec
            )
            w_start = max(prev_bound or 0.0, s_sec - 0.35)
            w_end = min(nxt_bound if nxt_bound is not None else dur_sec, e_sec + 0.35)
            if w_end <= w_start + 0.08:
                w_start, w_end = max(0.0, s_sec), min(dur_sec, max(s_sec + 0.2, e_sec))

            f0 = max(0, min(n_frames - 1, int(round(w_start / frame_sec))))
            f1 = max(f0 + 1, min(n_frames, int(round(w_end / frame_sec))))

            morae = [_token_to_ctc_morae(ln.tokens[ti].text, ln.tokens[ti].kana, line_lang) for ti in sing_idx]
            weights = np.array(
                [estimate_syllable_weight(ln.tokens[ti].text, line_lang, ln.tokens[ti].kana) for ti in sing_idx],
                dtype=np.float32,
            )
            emit, blank_s = _build_token_emission_scores(morae, weights.tolist(), log_probs, vocab, vad, onset)
            spans = _viterbi_align_window(emit, blank_s, onset, weights, f0, f1)

            for ti, (fs, fe, conf) in zip(sing_idx, spans):
                ts = round(float(times[min(n_frames - 1, max(0, fs))]), 3)
                te = round(float(times[min(n_frames - 1, max(0, fe - 1))]) + frame_sec, 3)
                ln.tokens[ti].start = ts
                ln.tokens[ti].end = round(min(dur_sec, max(ts + 0.04, te)), 3)
                ln.tokens[ti].confidence = conf
                ln.tokens[ti].manual = False

            _finalize_line_tokens(ln, dur_sec, onset if snap_onsets else None, frame_sec)
            rep(72 + int(24 * (pos_i + 1) / len(singing_line_indices)), f"正在对齐第 {pos_i + 1}/{len(singing_line_indices)} 句…")
    else:
        # Global untimed alignment across active vocal span of the whole track
        all_items: list[tuple[int, int, str, float]] = []
        for li in singing_line_indices:
            ln = doc.lines[li]
            line_lang = detect_line_language(ln.plain, eff_lang)
            for ti, tok in enumerate(ln.tokens):
                if at._is_non_singing_char(tok.text):
                    continue
                m = _token_to_ctc_morae(tok.text, tok.kana, line_lang)
                w = estimate_syllable_weight(tok.text, line_lang, tok.kana)
                all_items.append((li, ti, m, w))

        if not all_items:
            raise ValueError("歌词中没有可对齐的音节。")

        # Detect active vocal bounds [f0, f1] to skip pure silence intro/outro
        active_frames = np.where(vad >= 0.25)[0]
        if len(active_frames) >= 10:
            f0 = max(0, int(active_frames[0]) - 5)
            f1 = min(n_frames, int(active_frames[-1]) + 8)
        else:
            f0, f1 = 0, n_frames

        check_cancel()
        morae = [item[2] for item in all_items]
        weights = np.array([item[3] for item in all_items], dtype=np.float32)
        emit, blank_s = _build_token_emission_scores(morae, weights.tolist(), log_probs, vocab, vad, onset)
        spans = _viterbi_align_window(emit, blank_s, onset, weights, f0, f1)
        check_cancel()

        for (li, ti, _, _), (fs, fe, conf) in zip(all_items, spans):
            tok = doc.lines[li].tokens[ti]
            ts = round(float(times[min(n_frames - 1, max(0, fs))]), 3)
            te = round(float(times[min(n_frames - 1, max(0, fe - 1))]) + frame_sec, 3)
            tok.start = ts
            tok.end = round(min(dur_sec, max(ts + 0.04, te)), 3)
            tok.confidence = conf
            tok.manual = False

        for li in singing_line_indices:
            _finalize_line_tokens(doc.lines[li], dur_sec, onset if snap_onsets else None, frame_sec)

    rep(100, f"多语种自动打轴初稿完成（{LANG_LABELS.get(eff_lang, eff_lang)}）")
    return doc


def _finalize_line_tokens(
    ln: Any,
    dur_sec: float,
    onset: np.ndarray | None,
    frame_sec: float,
) -> None:
    """Enforce monotonic non-overlapping timestamps inside a line and gently snap to local onset peaks."""
    import auto_timing as at

    timed_idx = [i for i, t in enumerate(ln.tokens) if t.start is not None]
    if not timed_idx:
        return

    # Gentle onset snapping within +-50ms
    if onset is not None and len(onset) > 4:
        rad = max(1, int(round(0.05 / frame_sec)))
        n_f = len(onset)
        for pos_k, ti in enumerate(timed_idx):
            tok = ln.tokens[ti]
            assert tok.start is not None
            c = int(round(tok.start / frame_sec))
            lo = max(0, c - rad)
            hi = min(n_f - 1, c + rad)
            if hi > lo:
                best = lo + int(np.argmax(onset[lo : hi + 1]))
                if float(onset[best]) >= 0.22:
                    cand = round(best * frame_sec, 3)
                    prev_min = (ln.tokens[timed_idx[pos_k - 1]].start + 0.03) if pos_k > 0 else 0.0
                    next_max = (
                        (ln.tokens[timed_idx[pos_k + 1]].start - 0.03)
                        if pos_k + 1 < len(timed_idx)
                        else (tok.end or cand + 0.3)
                    )
                    if prev_min <= cand <= next_max:
                        tok.start = cand

    # Enforce monotonic contiguous ends across singing tokens (keeping spaces/punct untimed cleanly)
    for pos_k, ti in enumerate(timed_idx):
        cur = ln.tokens[ti]
        assert cur.start is not None
        if pos_k > 0:
            prev = ln.tokens[timed_idx[pos_k - 1]]
            assert prev.start is not None
            if cur.start < prev.start + 0.025:
                cur.start = round(prev.start + 0.025, 3)
        if pos_k + 1 < len(timed_idx):
            nxt = ln.tokens[timed_idx[pos_k + 1]]
            assert nxt.start is not None
            # Close small gaps <= 0.18s cleanly; preserve intentional breath/pause gaps
            if cur.end is None or cur.end > nxt.start or (nxt.start - cur.end) <= 0.18:
                cur.end = round(max(cur.start + 0.025, nxt.start), 3)
        else:
            if cur.end is None or cur.end <= cur.start:
                cur.end = round(min(dur_sec, cur.start + 0.25), 3)

    # Clear start/end on non-singing tokens (spaces / punctuation) so they ride seamlessly with neighbors
    for tok in ln.tokens:
        if at._is_non_singing_char(tok.text):
            tok.start = None
            tok.end = None
            tok.confidence = 1.0

    ln.anchor_start = ln.start_sec
    ln.anchor_end = ln.end_sec
