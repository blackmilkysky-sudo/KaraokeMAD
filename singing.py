"""Local kana CTC recognition, multi-source dictionary candidates, and CTC probability scoring."""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

import lyrics
import model_kit
from proofing import Finding
import readings

sys.path.insert(0, str(Path(__file__).with_name('vendor')))


# Curated common Japanese lyric multi-readings and frequent poetic ateji (Tier-1 trusted).
ALTERNATES: dict[str, tuple[str, ...]] = {
    # Time, dates & durations
    '明日': ('あす', 'あした', 'みょうにち'),
    '今日': ('きょう', 'こんにち'),
    '昨日': ('きのう', 'さくじつ'),
    '今夜': ('こんや', 'こよい'),
    '今宵': ('こよい',),
    '毎日': ('まいにち', 'ひび'),
    '日々': ('ひび', 'にちにち'),
    '時間': ('じかん', 'とき'),
    '瞬間': ('しゅんかん', 'とき', 'いま'),
    '時代': ('じだい', 'とき'),
    '永遠': ('えいえん', 'とわ'),
    '未来': ('みらい', 'あした', 'あす'),
    '現在': ('げんざい', 'いま'),
    '過去': ('かこ', 'きのう'),
    '季節': ('きせつ', 'とき'),
    '一時': ('いちじ', 'いっとき', 'ひととき'),
    '一日': ('いちにち', 'ついたち', 'ひとひ'),
    '一生': ('いっしょう', 'ひとよ'),
    '一夜': ('いちや', 'ひとよ'),
    '朝': ('あさ', 'あした'),
    '昼': ('ひる', 'ちゅう'),
    '夕': ('ゆう', 'ゆうべ'),
    '夜': ('よる', 'よ', 'や'),
    '黄昏': ('たそがれ', 'こうこん'),
    '刹那': ('せつな', 'とき'),
    # World, nature & cosmos
    '世界': ('せかい', 'よのなか', 'ほし'),
    '宇宙': ('うちゅう', 'そら'),
    '地球': ('ちきゅう', 'ほし'),
    '天空': ('てんくう', 'そら'),
    '空': ('そら', 'から', 'くう'),
    '星': ('ほし', 'せい', 'ぼし'),
    '星空': ('ほしぞら', 'そら'),
    '月': ('つき', 'げつ', 'がつ'),
    '月光': ('げっこう', 'ひかり'),
    '太陽': ('たいよう', 'ひ'),
    '光': ('ひかり', 'こう'),
    '闇': ('やみ', 'あん'),
    '影': ('かげ', 'えい'),
    '炎': ('ほのお', 'えん'),
    '火': ('ひ', 'か'),
    '水': ('みず', 'すい'),
    '海': ('うみ', 'かい'),
    '風': ('かぜ', 'ふう'),
    '雨': ('あめ', 'う'),
    '雪': ('ゆき', 'せつ'),
    '花': ('はな', 'か'),
    '桜': ('さくら', 'おう'),
    '大地': ('だいち', 'ち'),
    '泡沫': ('うたかた', 'ほうまつ'),
    '故郷': ('こきょう', 'ふるさと'),
    '日本': ('にほん', 'にっぽん'),
    # Pronouns & people
    '私': ('わたし', 'わたくし', 'あたし'),
    '僕': ('ぼく', 'わたし'),
    '俺': ('おれ', 'ぼく'),
    '君': ('きみ', 'くん', 'あなた'),
    '貴方': ('あなた', 'きみ'),
    '彼': ('かれ', 'あのひと'),
    '彼女': ('かのじょ', 'あのこ'),
    '人': ('ひと', 'じん', 'にん'),
    '人々': ('ひとびと', 'みんな'),
    '一人': ('ひとり', 'いちにん'),
    '二人': ('ふたり', 'ににん'),
    '皆': ('みんな', 'みな'),
    '誰': ('だれ', 'た'),
    '少女': ('しょうじょ', 'おとめ', 'ひと'),
    '少年': ('しょうねん', 'ぼく'),
    '大人': ('おとな', 'たいじん'),
    '子供': ('こども', 'こ'),
    '友達': ('ともだち', 'とも'),
    '仲間': ('なかま', 'とも'),
    '神': ('かみ', 'しん'),
    '神様': ('かみさま', 'かみ'),
    # Body, emotion & lyric staples
    '身体': ('からだ', 'しんたい'),
    '体': ('からだ', 'たい'),
    '心': ('こころ', 'しん', 'むね'),
    '魂': ('たましい', 'こころ'),
    '命': ('いのち', 'めい'),
    '生命': ('せいめい', 'いのち'),
    '鼓動': ('こどう', 'おと'),
    '瞳': ('ひとみ', 'め'),
    '目': ('め', 'もく'),
    '手': ('て', 'しゅ'),
    '声': ('こえ', 'せい'),
    '音': ('おと', 'ね', 'おん'),
    '涙': ('なみだ', 'るい'),
    '笑顔': ('えがお', 'かお'),
    '微笑': ('びしょう', 'ほほえみ', 'えみ'),
    '記憶': ('きおく', 'おもいで'),
    '想': ('おもい', 'そう'),
    '想い': ('おもい', 'こころ'),
    '夢': ('ゆめ', 'む'),
    '希望': ('きぼう', 'のぞみ', 'ひかり'),
    '奇跡': ('きせき', 'みらくる'),
    '運命': ('うんめい', 'さだめ'),
    '宿命': ('しゅくめい', 'さだめ'),
    '約束': ('やくそく', 'ちかい'),
    '真実': ('しんじつ', 'ほんとう', 'まこと'),
    '現実': ('げんじつ', 'いま'),
    '本当': ('ほんとう', 'ほんと'),
    '本気': ('ほんき', 'まじ'),
    '嘘': ('うそ', 'いつわり'),
    '理由': ('りゆう', 'わけ'),
    '意味': ('いみ', 'わけ'),
    '言葉': ('ことば', 'おもい'),
    '旋律': ('せんりつ', 'めろでぃ'),
    '絆': ('きずな', 'つながり'),
    '愛': ('あい', 'こい'),
    '恋': ('こい', 'あい'),
    '翼': ('つばさ', 'はね'),
    '羽': ('はね', 'う'),
    '美': ('び', 'み'),
    # Common Japanese multi-reading nouns / interrogatives / colors
    '人気': ('にんき', 'ひとけ'),
    '何': ('なん', 'なに'),
    '何処': ('どこ', 'いずこ'),
    '何故': ('なぜ', 'なにゆえ'),
    '何時': ('いつ', 'なんじ'),
    '如何': ('どう', 'いかが'),
    '生物': ('せいぶつ', 'なまもの', 'いきもの'),
    '方': ('ほう', 'かた', 'がた'),
    '間': ('あいだ', 'ま', 'かん'),
    '中': ('なか', 'ちゅう', 'じゅう'),
    '上': ('うえ', 'かみ', 'じょう'),
    '下': ('した', 'しも', 'げ'),
    '前': ('まえ', 'ぜん'),
    '後': ('あと', 'うしろ', 'ご'),
    '外': ('そと', 'がい'),
    '内': ('うち', 'ない'),
    '先': ('さき', 'せん'),
    '側': ('そば', 'がわ'),
    '場所': ('ばしょ', 'ここ', 'そこ'),
    '街': ('まち', 'がい'),
    '道': ('みち', 'どう'),
    '扉': ('とびら', 'どあ'),
    '紅': ('くれない', 'べに', 'あか'),
    '蒼': ('あお', 'そう'),
    '碧': ('あお', 'みどり', 'へき'),
    '翠': ('みどり', 'すい'),
    '白銀': ('しろがね', 'はくぎん'),
    '漆黒': ('しっこく', 'くろ'),
    '黄金': ('おうごん', 'こがね'),
}

_VOWEL_CLASS = {
    **dict.fromkeys('あかさたなはまやらわがざだばぱぁゃ', 'a'),
    **dict.fromkeys('いきしちにひみりぎじぢびぴぃ', 'i'),
    **dict.fromkeys('うくすつぬふむゆるぐずづぶぷぅゅゔ', 'u'),
    **dict.fromkeys('えけせてねへめれげぜでべぺぇ', 'e'),
    **dict.fromkeys('おこそとのほもよろをごぞどぼぽぉょ', 'o'),
}
_LONG_FOLLOWERS = {
    'a': ('あ',),
    'i': ('い',),
    'u': ('う',),
    'e': ('え', 'い'),
    'o': ('お', 'う'),
}
_HIRAGANA_PREFIX = re.compile(r'^[ぁ-んァ-ヶー]+')


@dataclass
class FrameLogProbs:
    """Stitched full-audio frame-level log-softmax probabilities from one CTC pass."""
    log_probs: object  # np.ndarray of shape (T, V), float32
    frame_sec: float
    total_sec: float

    def slice(self, t0: float, t1: float):
        n = len(self.log_probs)
        if n == 0 or self.frame_sec <= 0 or t1 <= t0 or t0 >= self.total_sec:
            return self.log_probs[0:0]
        f0 = max(0, min(n - 1, int(math.floor(max(0.0, t0) / self.frame_sec))))
        f1 = max(f0 + 1, min(n, int(math.ceil(min(self.total_sec, t1) / self.frame_sec))))
        return self.log_probs[f0:f1]


@dataclass
class Target:
    word: object
    kana: str
    first: int
    last: int
    start: float | None
    end: float | None
    precise: bool


@dataclass
class CtcScoreResult:
    best_kana: str
    margin: float
    norm_margin: float
    best_avg_lp: float
    default_avg_lp: float
    fit_loss: float
    heard_gap: float
    n_frames: int
    bounded: bool
    scores: dict[str, float]


def decode(path):
    import imageio_ffmpeg, numpy as np
    args = [
        imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-v', 'error',
        '-i', str(Path(path).resolve(strict=True)),
        '-map', '0:a:0', '-ar', '16000', '-ac', '1', '-f', 'f32le', '-',
    ]
    out = subprocess.run(args, capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if out.returncode or len(out.stdout) < 16000:
        raise ValueError('音频读取失败或短于 0.25 秒。' + out.stderr.decode('utf8', 'replace')[:160])
    return np.frombuffer(out.stdout, dtype='<f4')


def _run_recognise(samples, report, passes=2, return_probs=False, cancelled=None):
    if cancelled is not None and cancelled():
        raise InterruptedError('已取消自动打轴')
    import numpy as np, ort_backend
    ort = ort_backend.runtime()
    if not all(model_kit.ready(n) for n in (model_kit.KANA, model_kit.VOCAB)):
        raise ValueError('日语听音模型缺失，请重新安装。')
    vocab_to_id = json.loads((model_kit.FOLDER / model_kit.VOCAB).read_text('utf8'))
    vocab = {idx: char for char, idx in vocab_to_id.items()}
    vocab_size = len(vocab_to_id)
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(4, os.cpu_count() or 1)
    session = ort.InferenceSession(
        str(model_kit.FOLDER / model_kit.KANA),
        sess_options=options,
        providers=['CPUExecutionProvider'],
    )
    name = session.get_inputs()[0].name
    total_sec = len(samples) / 16000.0
    # Repeat with shifted chunk boundaries. Context changes provide a stability check.
    results = []
    probs_results = []
    for p in range(passes):
        events = []
        lp_chunks = []
        size = 16000 * 11
        for start in range(-p * (size // 2), len(samples), size):
            if cancelled is not None and cancelled():
                raise InterruptedError('已取消自动打轴')
            low = max(0, start)
            end = min(len(samples), start + size)
            if end <= low:
                continue
            a = max(0, low - 16000)
            b = min(len(samples), end + 16000)
            report(
                (p + low / max(1, len(samples))) / passes,
                '听音核对  %d/%d    %.0f / %.0f 秒' % (p + 1, passes, low / 16000, len(samples) / 16000),
            )
            clip = samples[a:b]
            if len(clip) < 4000 or clip.std() < 0.0001:
                if return_probs:
                    est_n = max(1, int(round((end - low) / 320.0)))
                    blank_lp = np.full((est_n, vocab_size), -8.0, dtype=np.float32)
                    blank_lp[:, 0] = -0.01
                    lp_chunks.append(blank_lp)
                continue
            x = (clip - clip.mean()) / (clip.std() + 1e-7)
            logits = session.run(None, {name: x[None, :]})[0][0]
            m = logits.max(axis=1, keepdims=True)
            shifted = logits - m
            exp_sum = np.exp(shifted).sum(axis=1, keepdims=True)
            log_probs = shifted - np.log(exp_sum)
            ids = logits.argmax(axis=1)
            peaks = 1.0 / exp_sum[:, 0]
            n_frames = len(ids)
            last = None
            keep_first = None
            keep_last = None
            low_sec = low / 16000.0
            end_sec = end / 16000.0
            frame_dur = len(clip) / max(1, n_frames) / 16000.0
            a_sec = a / 16000.0
            for i, token in enumerate(ids):
                t = a_sec + (i + 0.5) * frame_dur
                if low_sec <= t < end_sec:
                    if keep_first is None:
                        keep_first = i
                    keep_last = i + 1
                    if token >= 3 and token != last:
                        events.append((round(t, 3), vocab[int(token)], round(float(peaks[i]), 4)))
                last = token
            if return_probs:
                if keep_first is not None and keep_last is not None:
                    lp_chunks.append(log_probs[keep_first:keep_last].astype(np.float32))
                else:
                    est_n = max(1, int(round((end - low) / 320.0)))
                    blank_lp = np.full((est_n, vocab_size), -8.0, dtype=np.float32)
                    blank_lp[:, 0] = -0.01
                    lp_chunks.append(blank_lp)
        results.append(events)
        if return_probs:
            if lp_chunks:
                full_lp = np.concatenate(lp_chunks, axis=0)
            else:
                full_lp = np.zeros((0, vocab_size), dtype=np.float32)
            actual_frame_sec = total_sec / max(1, len(full_lp)) if len(full_lp) else 0.02
            probs_results.append(FrameLogProbs(full_lp, actual_frame_sec, total_sec))
    if return_probs:
        return results, probs_results, vocab_to_id
    return results


def recognise(samples, report, passes=2, cancelled=None):
    return _run_recognise(samples, report, passes=passes, return_probs=False, cancelled=cancelled)


def recognise_frames(samples, report, passes=2, cancelled=None):
    """Run local CTC recognition returning greedy events, frame log-probs, and vocab."""
    return _run_recognise(samples, report, passes=passes, return_probs=True, cancelled=cancelled)


# --- Multi-source offline dictionary candidate lookup ---

@lru_cache(maxsize=1)
def _kanwa():
    try:
        from pykakasi.kanji import Kanwa
        return Kanwa()
    except Exception:
        return None


def _clean_cand(raw: str, max_len: int) -> str:
    k = readings._hiragana((raw or '').strip())
    if not k or len(k) > max_len or not readings.KANA.fullmatch(k):
        return ''
    return k


@lru_cache(maxsize=4096)
def _janome_surface_readings(surface: str) -> tuple[frozenset[str], frozenset[str]]:
    """Query Janome IPAdic directly for (general_lexical, proper_noun) kana readings."""
    general: set[str] = set()
    proper: set[str] = set()
    if not surface:
        return frozenset(), frozenset()
    max_len = len(surface) * 4 + 2
    try:
        tok = readings._tokenizer()
        sys_dic = tok.sys_dic
        matcher = tok.matcher
        entries = sys_dic.lookup(surface.encode('utf-8'), matcher)
    except Exception:
        return frozenset(), frozenset()
    for entry in entries:
        if entry[1] != surface:
            continue
        try:
            extra = sys_dic.lookup_extra(entry[0])
        except Exception:
            continue
        if len(extra) < 5:
            continue
        pos = str(extra[0] or '')
        base_form = str(extra[3] or '')
        reading = _clean_cand(str(extra[4] or ''), max_len)
        if not reading:
            continue
        if pos.startswith('名詞,固有名詞'):
            proper.add(reading)
        elif base_form == surface or pos.startswith(('名詞,', '副詞', '連体詞', '接続詞', '感動詞', '接頭詞')):
            # Exclude bare verb/adjective stem fragments when surface != base_form
            if base_form != surface and pos.startswith(('動詞,', '形容詞,')):
                continue
            general.add(reading)
    return frozenset(general), frozenset(proper - general)


@lru_cache(maxsize=4096)
def _kanwa_surface_readings(surface: str) -> tuple[str, ...]:
    """Query bundled pykakasi Kanwa dictionary for ordered kana readings."""
    if not surface:
        return ()
    kanwa = _kanwa()
    if kanwa is None:
        return ()
    max_len = len(surface) * 4 + 2
    try:
        bucket = kanwa.load(surface[0])
        raw_list = bucket.get(surface) if isinstance(bucket, dict) else None
    except Exception:
        return ()
    if not raw_list:
        return ()
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in raw_list:
        raw = item[0] if isinstance(item, (tuple, list)) and item else item
        k = _clean_cand(str(raw or ''), max_len)
        if k and k not in seen_set:
            seen_set.add(k)
            seen.append(k)
    return tuple(seen)


@lru_cache(maxsize=4096)
def _static_candidates(surface: str, right_tail: str = '') -> tuple[frozenset[str], tuple[str, ...]]:
    """Collect (trusted_readings, ordered_extended_readings) from built-in offline dictionaries."""
    trusted: set[str] = set()
    extended: list[str] = []
    extended_set: set[str] = set()
    max_len = len(surface) * 4 + 2

    # 1. Curated lyric alternates
    for r in ALTERNATES.get(surface, ()):
        k = _clean_cand(r, max_len)
        if k:
            trusted.add(k)

    # 2. Janome IPAdic exact surface lookup
    j_gen, j_prop = _janome_surface_readings(surface)
    trusted.update(j_gen)

    # 3. Okurigana-aware stem lookup (e.g. 行 + く -> 行く -> い / ゆ)
    if right_tail and readings.HAN.fullmatch(surface):
        for klen in range(1, min(4, len(right_tail)) + 1):
            compound = surface + right_tail[:klen]
            cg, cp = _janome_surface_readings(compound)
            for reading in cg:
                parts = readings._align(compound, reading)
                if len(parts) == 1 and parts[0][0] == 0 and parts[0][1] == len(surface):
                    stem = _clean_cand(parts[0][2], max_len)
                    if stem:
                        trusted.add(stem)
            for reading in _kanwa_surface_readings(compound):
                parts = readings._align(compound, reading)
                if len(parts) == 1 and parts[0][0] == 0 and parts[0][1] == len(surface):
                    stem = _clean_cand(parts[0][2], max_len)
                    if stem and stem not in trusted and stem not in extended_set:
                        extended_set.add(stem)
                        extended.append(stem)

    # 4. pykakasi fallback (preserves legacy trusted behavior)
    if readings.HAN.fullmatch(surface):
        fb = _clean_cand(readings._fallback(surface), max_len)
        if fb:
            trusted.add(fb)

    # 5. Full pykakasi Kanwa multi-readings + Janome proper-noun readings (Tier-2 extended)
    for r in _kanwa_surface_readings(surface):
        if r not in trusted and r not in extended_set:
            extended_set.add(r)
            extended.append(r)
    for r in sorted(j_prop):
        if r not in trusted and r not in extended_set:
            extended_set.add(r)
            extended.append(r)

    return frozenset(trusted), tuple(extended)


def _normalize_extra_lexicon(extra_lexicon) -> dict[str, set[str]]:
    """Accept either {surface: kana} dict or reading_lexicon entries list."""
    mapping: dict[str, set[str]] = defaultdict(set)
    if not extra_lexicon:
        return mapping
    if isinstance(extra_lexicon, dict):
        if isinstance(extra_lexicon.get('entries'), list):
            extra_lexicon = extra_lexicon['entries']
        else:
            for surf, val in extra_lexicon.items():
                if not isinstance(surf, str):
                    continue
                vals = val if isinstance(val, (list, tuple, set)) else (val,)
                for v in vals:
                    k = _clean_cand(str(v or ''), len(surf) * 4 + 2)
                    if k:
                        mapping[surf.strip()].add(k)
            return mapping
    if isinstance(extra_lexicon, (list, tuple)):
        for item in extra_lexicon:
            if not isinstance(item, dict):
                continue
            surf = str(item.get('surface') or item.get('表记') or '').strip()
            kana = re.sub(r'[\s　]+', '', str(item.get('kana') or item.get('假名') or ''))
            if surf and kana:
                k = _clean_cand(kana, len(surf) * 4 + 2)
                if k:
                    mapping[surf].add(k)
    return mapping


def dictionary_candidates(
    surface: str,
    right_context: str = '',
    song_variants: set[str] | None = None,
    extra_lexicon: dict[str, set[str]] | None = None,
    max_extended: int = 16,
) -> tuple[set[str], list[str]]:
    """Return (trusted_set, extended_list) candidate kana readings for ``surface``."""
    m = _HIRAGANA_PREFIX.match(right_context or '')
    right_tail = readings._hiragana(m.group(0)[:4]) if m else ''
    base_trusted, base_extended = _static_candidates(surface, right_tail)
    trusted = set(base_trusted)
    if song_variants:
        trusted.update(k for k in song_variants if readings.KANA.fullmatch(k))
    if extra_lexicon and surface in extra_lexicon:
        trusted.update(extra_lexicon[surface])
    extended = [k for k in base_extended if k not in trusted][:max_extended]
    return trusted, extended


# --- Singing-aware CTC forward probability scoring ---

def spoken_variants(kana: str) -> list[str]:
    """Return spoken pronunciation realizations matching kaiwa-kana-ctc (OpenJTalk) conventions."""
    norm = readings._hiragana(kana or '').replace('ぢ', 'じ').replace('づ', 'ず')
    if not norm:
        return []
    variants = [norm]
    # OpenJTalk represents Japanese long vowels as 'ー' (e.g., きょう -> きょー, ほんとう -> ほんとー)
    out: list[str] = []
    for ch in norm:
        if out:
            prev_cls = _VOWEL_CLASS.get(out[-1])
            if prev_cls and ch in _LONG_FOLLOWERS[prev_cls]:
                out.append('ー')
                continue
        out.append(ch)
    long_form = ''.join(out)
    if long_form != norm:
        variants.append(long_form)
    return variants


def ctc_log_prob(
    log_probs,
    token_ids: list[int],
    blank_id: int = 0,
    sep_id: int = 2,
    long_id: int = 84,
    sustain_penalty: float = 0.25,
    non_vocalic_ids: tuple[int, ...] = (37, 82),  # っ, ん
) -> float:
    """Exact singing-aware CTC forward log-likelihood over frame log-probs (T x V)."""
    import numpy as np

    T = len(log_probs)
    L = len(token_ids)
    if T == 0:
        return -math.inf
    V = log_probs.shape[1]
    if sep_id < V and sep_id != blank_id:
        blank_lp = np.logaddexp(log_probs[:, blank_id], log_probs[:, sep_id]).astype(np.float64)
    else:
        blank_lp = log_probs[:, blank_id].astype(np.float64)
    if L == 0:
        return float(blank_lp.sum())

    repeats = sum(1 for k in range(1, L) if token_ids[k] == token_ids[k - 1])
    if T < L + repeats:
        return -math.inf

    ids_arr = np.asarray(token_ids, dtype=np.int64)
    tok_lp = log_probs[:, ids_arr].astype(np.float64)  # (T, L)

    # Singing sustains vowels and often emits 'ー' during held notes.
    # Entering a syllable always requires the syllable token itself; staying on a vocalic
    # syllable may continue on 'ー' with a small penalty so explicit 'ー' still wins when sung.
    if long_id < V:
        long_col = log_probs[:, long_id].astype(np.float64) - sustain_penalty
        vocalic = np.array(
            [tid != long_id and tid not in non_vocalic_ids for tid in token_ids],
            dtype=bool,
        )
        stay_lp = tok_lp.copy()
        if vocalic.any():
            stay_lp[:, vocalic] = np.logaddexp(tok_lp[:, vocalic], long_col[:, None])
    else:
        stay_lp = tok_lp

    skip_ok = np.zeros(L, dtype=bool)
    if L > 1:
        skip_ok[1:] = ids_arr[1:] != ids_arr[:-1]

    alpha_b = np.full(L + 1, -np.inf, dtype=np.float64)
    alpha_c = np.full(L, -np.inf, dtype=np.float64)
    alpha_b[0] = blank_lp[0]
    alpha_c[0] = tok_lp[0, 0]

    for t in range(1, T):
        nb = np.empty_like(alpha_b)
        nb[0] = alpha_b[0] + blank_lp[t]
        nb[1:] = np.logaddexp(alpha_b[1:], alpha_c) + blank_lp[t]

        enter = alpha_b[:-1].copy()
        if L > 1:
            skip_vals = np.where(skip_ok[1:], alpha_c[:-1], -np.inf)
            enter[1:] = np.logaddexp(enter[1:], skip_vals)
        nc = np.logaddexp(alpha_c + stay_lp[t], enter + tok_lp[t])
        alpha_b, alpha_c = nb, nc

    return float(np.logaddexp(alpha_b[-1], alpha_c[-1]))


def _encode_kana(seq: str, vocab_to_id: dict[str, int]) -> list[int] | None:
    ids: list[int] = []
    for ch in seq:
        tid = vocab_to_id.get(ch)
        if tid is None or tid < 3:
            return None
        ids.append(int(tid))
    return ids


def score_kana_window(
    lp_win,
    vocab_to_id: dict[str, int],
    kana: str,
    ctx_left: str = '',
    ctx_right: str = '',
) -> float:
    """Score a candidate kana reading (with optional left/right anchor kana) over a frame slice."""
    blank_id = int(vocab_to_id.get('[PAD]', 0))
    sep_id = int(vocab_to_id.get('|', 2))
    long_id = int(vocab_to_id.get('ー', 84))
    non_vocalic = tuple(int(vocab_to_id[c]) for c in ('っ', 'ん') if c in vocab_to_id)
    if ctx_left and _encode_kana(ctx_left, vocab_to_id) is None:
        ctx_left = ''
    if ctx_right and _encode_kana(ctx_right, vocab_to_id) is None:
        ctx_right = ''
    best = -math.inf
    for variant in spoken_variants(kana):
        ids = _encode_kana(ctx_left + variant + ctx_right, vocab_to_id)
        if not ids:
            continue
        val = ctc_log_prob(
            lp_win,
            ids,
            blank_id=blank_id,
            sep_id=sep_id,
            long_id=long_id,
            non_vocalic_ids=non_vocalic,
        )
        if val > best:
            best = val
    return best


def _extract_window(u, chain, events, mapping):
    """Determine the local acoustic window [t0, t1] and context kana (ctx_l, ctx_r) for target ``u``."""
    def anchor(idx):
        return (
            0 <= idx < len(chain)
            and mapping[idx] is not None
            and chain[idx][0] == events[mapping[idx]][1]
            and chain[idx][1].word.row == u.word.row
        )

    l, r = u.first, u.last
    has_l = anchor(l - 1)
    has_r = anchor(r)
    ctx_l = chain[l - 1][0] if has_l else ''
    ctx_r = chain[r][0] if has_r else ''

    if has_l and has_r:
        t0 = max(0.0, events[mapping[l - 1]][0] - 0.10)
        t1 = events[mapping[r]][0] + 0.10
        if u.precise and (t0 < u.start - 0.50 or t1 > u.end + 0.50):
            return max(0.0, u.start - 0.10), u.end + 0.12, '', '', True
        return t0, t1, ctx_l, ctx_r, True

    if u.precise:
        use_l = has_l and abs(events[mapping[l - 1]][0] - u.start) < 0.35
        use_r = has_r and abs(events[mapping[r]][0] - u.end) < 0.35
        t0 = max(0.0, (events[mapping[l - 1]][0] - 0.08) if use_l else (u.start - 0.08))
        t1 = (events[mapping[r]][0] + 0.08) if use_r else (u.end + 0.12)
        return t0, t1, (ctx_l if use_l else ''), (ctx_r if use_r else ''), True

    hits = [j for j in mapping[l:r] if j is not None]
    if not hits:
        return None
    t0 = max(0.0, (events[mapping[l - 1]][0] - 0.08) if has_l else (events[hits[0]][0] - 0.12))
    t1 = (events[mapping[r]][0] + 0.08) if has_r else (events[hits[-1]][0] + 0.12)
    bounded = False
    if (l == 0 or chain[l - 1][1].word.row != u.word.row) and has_r and mapping[r] == hits[-1] + 1:
        bounded = anchor(r + 1)
    if (r == len(chain) or chain[r][1].word.row != u.word.row) and has_l and mapping[l - 1] == hits[0] - 1:
        bounded = anchor(l - 2)
    return t0, t1, (ctx_l if has_l else ''), (ctx_r if has_r else ''), bounded


def score_unit_candidates(
    u,
    chain,
    events,
    mapping,
    frame_probs: FrameLogProbs,
    vocab_to_id: dict[str, int],
    candidates: list[str],
    heard: str = '',
) -> CtcScoreResult | None:
    """Score current reading and all dictionary candidates over ``u``'s acoustic window."""
    if not candidates or u.kana == '?':
        return None
    win = _extract_window(u, chain, events, mapping)
    if win is None:
        return None
    t0, t1, ctx_l, ctx_r, bounded = win
    dur = t1 - t0
    if dur < 0.06 or dur > 4.5:
        return None
    lp_win = frame_probs.slice(t0, t1)
    n_frames = len(lp_win)
    if n_frames < 3:
        return None

    default_score = score_kana_window(lp_win, vocab_to_id, u.kana, ctx_l, ctx_r)
    if not math.isfinite(default_score):
        return None

    scores: dict[str, float] = {u.kana: default_score}
    best_kana = u.kana
    best_score = default_score
    for cand in candidates:
        if cand == u.kana or cand in scores:
            continue
        sc = score_kana_window(lp_win, vocab_to_id, cand, ctx_l, ctx_r)
        if math.isfinite(sc):
            scores[cand] = sc
            if sc > best_score:
                best_score = sc
                best_kana = cand

    blank_id = int(vocab_to_id.get('[PAD]', 0))
    ceiling = float(lp_win.max(axis=1).sum())
    active_frames = max(1, int((lp_win[:, blank_id] < -0.5).sum()))
    fit_loss = max(0.0, (ceiling - best_score) / active_frames)

    heard_gap = 0.0
    if heard and _comparable(heard) != _comparable(best_kana):
        heard_sc = score_kana_window(lp_win, vocab_to_id, heard, ctx_l, ctx_r)
        if math.isfinite(heard_sc):
            heard_gap = max(0.0, heard_sc - best_score)

    margin = best_score - default_score
    return CtcScoreResult(
        best_kana=best_kana,
        margin=margin,
        norm_margin=margin / max(1, n_frames),
        best_avg_lp=best_score / max(1, n_frames),
        default_avg_lp=default_score / max(1, n_frames),
        fit_loss=fit_loss,
        heard_gap=heard_gap,
        n_frames=n_frames,
        bounded=bounded,
        scores=scores,
    )


def targets(lines, words):
    rows = defaultdict(list)
    for w in words:
        rows[w.row].append(w)
    chain = []
    units = []
    order = list(rows)
    intro_end = max(
        (
            n for n, row in enumerate(order[:5])
            if lyrics.CREDIT.match(lines[row].strip()) or re.search(r'\bCV[.：: ]', lines[row], re.I)
        ),
        default=-1,
    )
    for n, row in enumerate(order):
        text = lines[row].strip()
        if (n <= intro_end and not re.search(r'[ぁ-ん]{2,}', text)) or lyrics.CREDIT.match(text) or re.search(r'\bCV[.：: ]', text, re.I):
            continue
        group = rows[row]
        next_row = rows[order[n + 1]][0].tick if n + 1 < len(order) else None
        times = [w.tick for w in group]
        for i, w in enumerate(group):
            han = bool(readings.HAN.search(w.base))
            kana = readings._hiragana(w.reading if han else w.base)
            if not readings.KANA.fullmatch(kana):
                if not han:
                    continue
                kana = readings._fallback(w.base)
                if not readings.KANA.fullmatch(kana):
                    kana = '?'
            start = w.tick
            end = next((t for t in times[i + 1:] if t is not None and start is not None and t > start), next_row)
            precise = start is not None and times.count(start) == 1 and end is not None and 0 < end - start < 400
            if start is not None:
                start = start / 100
            end = end / 100 if end is not None else None
            unit = Target(w, kana, len(chain), len(chain) + len(kana), start, end, precise)
            if han:
                units.append(unit)
            spoken = {'は': 'わ', 'を': 'お', 'へ': 'え'}.get(kana, kana) if not han else kana
            chain.extend((char, unit) for char in spoken)
    return chain, units


def align(chain, events):
    """Minimum edit path with time penalties; no timestamps required."""
    m = len(events)
    if len(chain) * m > 20000000:
        raise ValueError('歌词和音频过长，请分曲核对。')
    prev = list(range(m + 1))
    steps = []
    for i, (char, u) in enumerate(chain):
        row = [i + 1]
        trace = bytearray(m + 1)
        left = u.start
        right = u.end
        margin = .28 if u.precise else .75
        for j, (t, actual, score) in enumerate(events, 1):
            penalty = 0 if char == actual else (.45 if actual == 'ー' and char in 'あいうえお' else 1.05)
            if left is not None and t < left - margin or right is not None and t > right + margin:
                penalty += 2.5
            diag = prev[j - 1] + penalty
            skip = prev[j] + 1
            extra = row[-1] + 1
            if diag <= skip and diag <= extra:
                row.append(diag)
            elif skip <= extra:
                trace[j] = 1
                row.append(skip)
            else:
                trace[j] = 2
                row.append(extra)
        steps.append(trace)
        prev = row
    mapping = [None] * len(chain)
    i, j = len(chain), m
    while i and j:
        move = steps[i - 1][j]
        if move == 0:
            mapping[i - 1] = j - 1
        if move != 2:
            i -= 1
        if move != 1:
            j -= 1
    return mapping


def observe(u, chain, events, mapping):
    def anchor(i):
        return (
            0 <= i < len(chain)
            and mapping[i] is not None
            and chain[i][0] == events[mapping[i]][1]
            and chain[i][1].word.row == u.word.row
        )

    l, r = u.first, u.last
    supported = anchor(l - 1) and anchor(r)
    hits = [j for j in mapping[l:r] if j is not None]
    if supported:
        hits = list(range(mapping[l - 1] + 1, mapping[r]))
    elif hits:
        hits = list(range(hits[0], hits[-1] + 1))
        if (l == 0 or chain[l - 1][1].word.row != u.word.row) and anchor(r) and mapping[r] == hits[-1] + 1:
            supported = (u.precise or (anchor(r + 1) and len(hits) == len(u.kana)))
        if (r == len(chain) or chain[r][1].word.row != u.word.row) and anchor(l - 1) and mapping[l - 1] == hits[0] - 1:
            supported = (u.precise or (anchor(l - 2) and len(hits) == len(u.kana)))
    if not hits:
        return '', 0, False, None
    part = [events[j] for j in hits]
    heard = ''.join(c for t, c, s in part)
    if u.precise and any(not u.start - .16 <= t <= u.end + .2 for t, c, s in part):
        supported = False
    return heard, min(score for t, c, score in part), supported, part[0][0]


def _comparable(value: str) -> str:
    return re.sub('ー', '', value).replace('ぢ', 'じ').replace('づ', 'ず')


def compare(lines, words, passes, probs=None, vocab=None, extra_lexicon=None):
    chain, units = targets(lines, words)
    if not units:
        raise ValueError('没有可核对的汉字歌词。')
    alignments = [align(chain, events) for events in passes]
    output = []
    times = {}
    variants = defaultdict(set)
    for u in units:
        if u.word.reading:
            variants[u.word.base].add(u.kana)
    extra_map = _normalize_extra_lexicon(extra_lexicon)
    use_ctc = bool(probs and vocab and len(probs) == len(passes))

    for u in units:
        w = u.word
        samples = [observe(u, chain, e, m) for e, m in zip(passes, alignments)]
        start = next((t for _, _, _, t in samples if t is not None), u.start)
        if start is not None:
            times[w.key] = start
        values = [s[0] for s in samples]
        actual = values[0]

        line_text = lines.get(w.row, '') if isinstance(lines, dict) else ''
        right_ctx = line_text[w.offset + len(w.base):] if line_text else ''
        trusted, extended = dictionary_candidates(
            w.base,
            right_context=right_ctx,
            song_variants=variants[w.base],
            extra_lexicon=extra_map,
        )
        all_candidates = [c for c in list(trusted) + extended if c != u.kana]

        greedy_any_match = bool(w.reading and any(_comparable(v) == _comparable(u.kana) and v for v in values))
        greedy_all_match = bool(w.reading and values and all(_comparable(v) == _comparable(u.kana) and v for v in values))

        # Run frame-level CTC candidate scoring when frame log-probs are available.
        ctc_evals: list[CtcScoreResult] = []
        ctc_winner = ''
        ctc_min_margin = 0.0
        ctc_min_norm = 0.0
        ctc_min_avg_lp = -math.inf
        ctc_all_bounded = False
        ctc_auto = False
        ctc_suggest = False

        if use_ctc and all_candidates:
            for e, m, fp, heard_val in zip(passes, alignments, probs, values):
                res = score_unit_candidates(u, chain, e, m, fp, vocab, all_candidates, heard=heard_val)
                if res is not None:
                    ctc_evals.append(res)
            if len(ctc_evals) == len(passes) and len(ctc_evals) >= 1:
                winners = {r.best_kana for r in ctc_evals}
                if len(winners) == 1:
                    cand = next(iter(winners))
                    if cand != u.kana and _comparable(cand) != _comparable(u.kana):
                        ctc_winner = cand
                        ctc_min_margin = min(r.margin for r in ctc_evals)
                        ctc_min_norm = min(r.norm_margin for r in ctc_evals)
                        ctc_min_avg_lp = min(r.best_avg_lp for r in ctc_evals)
                        ctc_max_fit_loss = max(r.fit_loss for r in ctc_evals)
                        ctc_max_heard_gap = max(r.heard_gap for r in ctc_evals)
                        ctc_all_bounded = all(r.bounded for r in ctc_evals)

                        if (
                            len(ctc_evals) >= 2
                            and ctc_all_bounded
                            and cand in trusted
                            and len(cand) >= 2
                            and 'ー' not in cand
                            and ctc_min_margin >= 4.5
                            and ctc_min_norm >= 0.12
                            and ctc_min_avg_lp >= -2.6
                            and ctc_max_fit_loss <= 1.8
                            and ctc_max_heard_gap <= 3.5
                        ):
                            ctc_auto = True
                            ctc_suggest = True
                        elif (
                            ctc_min_avg_lp >= -3.2
                            and ctc_max_fit_loss <= 2.6
                            and ctc_max_heard_gap <= 5.0
                            and (
                                (ctc_all_bounded and ctc_min_margin >= 2.2 and ctc_min_norm >= 0.06)
                                or (not ctc_all_bounded and ctc_min_margin >= 3.5 and ctc_min_norm >= 0.09)
                            )
                        ):
                            ctc_suggest = True

        # Skip when greedy matches current reading and CTC does not find a strong challenger.
        if greedy_any_match:
            if not ctc_suggest:
                continue
            if greedy_all_match and not ctc_auto and ctc_min_margin < 3.5:
                continue

        agreed = len(samples) >= 2 and bool(actual) and len(set(values)) == 1
        bounded = all(s[2] for s in samples)
        confidence = min(s[1] for s in samples)
        stable = agreed and bounded and confidence >= .80 and abs(samples[0][3] - samples[-1][3]) < .16

        greedy_auto = (
            stable
            and actual in trusted
            and len(actual) >= 2
            and 'ー' not in actual
            and actual != u.kana
        )
        # If CTC frame probabilities are available, ensure CTC does not contradict greedy_auto.
        if greedy_auto and ctc_evals:
            act_scores = [r.scores.get(actual, -math.inf) - r.scores.get(u.kana, -math.inf) for r in ctc_evals]
            if any(diff < -1.0 for diff in act_scores):
                greedy_auto = False

        detail = ' / '.join(dict.fromkeys(v[:14] for v in values if v))

        if ctc_auto:
            change = True
            hint = ctc_winner
            reason = f'词典候选 CTC 打分一致（+{ctc_min_margin:.1f}）'
            if detail and _comparable(detail) != _comparable(ctc_winner):
                reason += ' · 听音 ' + detail
        elif greedy_auto:
            change = True
            hint = actual
            reason = '两次听音与前后歌词一致'
        elif ctc_suggest:
            change = False
            hint = ctc_winner
            reason = f'词典候选 CTC 偏向「{ctc_winner}」（+{ctc_min_margin:.1f}）'
            if detail:
                reason += ' · 听音 ' + detail
        else:
            change = False
            hint = actual if agreed and (bounded or u.precise) and confidence > .48 and len(actual) <= len(u.kana) + 3 else ''
            if hint in u.kana or hint.startswith('ー'):
                hint = ''
            if not detail:
                reason = '未听清或时间位置不确定'
            else:
                reason = '听音待核对 · ' + detail

        if start is not None:
            reason = f'{int(start // 60):02d}:{start % 60:04.1f}  ' + reason
        output.append(Finding(w.key, reason, hint, auto=change))
    return output, times


def _load_default_lexicon():
    merged: dict[str, set[str]] = defaultdict(set)
    try:
        import lyric_files
        prefs = lyric_files.load_preferences()
        for k, v in _normalize_extra_lexicon(prefs.get('dictionary', {})).items():
            merged[k].update(v)
        app_cfg = prefs.get('app_settings') if isinstance(prefs.get('app_settings'), dict) else {}
        lex_file = str(app_cfg.get('default_lexicon_file') or '').strip()
        if lex_file and Path(lex_file).is_file():
            data = json.loads(Path(lex_file).read_text(encoding='utf-8-sig'))
            for k, v in _normalize_extra_lexicon(data).items():
                merged[k].update(v)
    except Exception:
        pass
    return {k: sorted(v) for k, v in merged.items()}


def _ctc_auto_fix_enabled() -> bool:
    try:
        import lyric_files
        prefs = lyric_files.load_preferences()
        app_cfg = prefs.get('app_settings') if isinstance(prefs.get('app_settings'), dict) else {}
        return bool(app_cfg.get('ctc_auto_fix', True))
    except Exception:
        return True


def run(path, lines, words, report, extract=False, extra_lexicon=None, auto_fix: bool | None = None):
    from tempfile import TemporaryDirectory
    from separate import separate
    report(0, '准备音频…')
    if extra_lexicon is None:
        extra_lexicon = _load_default_lexicon()
    if auto_fix is None:
        auto_fix = _ctc_auto_fix_enabled()
    with TemporaryDirectory(prefix='karaoke-proof-') as folder:
        if extract:
            _, path = separate(path, folder, lambda p, msg: report(.6 * p / 100, msg))
        base = .6 if extract else 0
        samples = decode(path)
        events, probs, vocab = recognise_frames(samples, lambda p, msg: report(base + (.95 - base) * p, msg))
        report(.96, '对齐演唱并对词典候选 CTC 打分…')
        found, times = compare(lines, words, events, probs=probs, vocab=vocab, extra_lexicon=extra_lexicon)
    if not auto_fix:
        for item in found:
            item.auto = False
    return found, times
