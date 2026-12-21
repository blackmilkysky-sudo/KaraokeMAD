"""Name extraction, multi-source online reading evidence (Wiki -> Bangumi -> Moegirl -> Baidu), and review results."""
from dataclasses import dataclass
import html
import json
import re
import time
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import lyrics
import readings

# Session-level fast-fail memory so unreachable ja.wikipedia.org does not stall every name.
_WIKI_UNREACHABLE_UNTIL = 0.0
_WIKI_COOLDOWN_SEC = 180.0


@dataclass
class Finding:
    key: tuple
    note: str
    kana: str = ""
    url: str = ""
    auto: bool = False
    verified: bool = False


def name_list(lines):
    found = {}
    for row, line in lines.items():
        credit = lyrics.CREDIT.match(line.strip())
        cast = re.search(r"(?:\(?\s*CV[.：: ]*|声優[：: ]+|声[：: ]+)", line, re.I)
        if credit or cast:
            # Limit the transmitted terms to bounded names, never entire lines.
            text = line.strip()[credit.end() :] if credit else line
            for match in readings.re.finditer(
                r"(?<!\p{Han})[\p{Han}々]{1,10}(?:[ 　][\p{Han}々]{1,6})?(?!\p{Han})", text
            ):
                name = match[0]
                if name not in ("声", "声優", "歌", "作曲", "作詞", "編曲", "編", "曲", "詞", "唄"):
                    found[name] = None
            continue
        parts = []
        for token in readings._tokenizer().tokenize(line):
            if token.part_of_speech.startswith("名詞,固有名詞,人名") and readings.HAN.fullmatch(token.surface):
                parts.append(token.surface)
            else:
                if parts and len("".join(parts)) >= 2:
                    found["".join(parts)] = None
                parts = []
        if parts and len("".join(parts)) >= 2:
            found["".join(parts)] = None
    return [
        name
        for name in found
        if any(readings.re.search(r"(?<!\p{Han})" + re.escape(name) + r"(?!\p{Han})", s) for s in lines.values())
    ]


def get(url, data=None, headers=None, timeout=6):
    req_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Utatsumugi/1.0",
        "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
    }
    if headers:
        req_headers.update(headers)
    req = Request(url, data=data, headers=req_headers)
    with urlopen(req, timeout=timeout) as r:
        return r.read(3500000).decode("utf8", "replace")


def _reading_pattern(name):
    return readings.re.compile(
        r"(?<!\p{Han})"
        + r"\s*".join(map(re.escape, name))
        + r"\s*[（(]\s*([ぁ-ゖァ-ヶー]{1,20}(?:[ 　・･]+[ぁ-ゖァ-ヶー]{1,20})?)\s*(?=[）)、,，;；/])"
    )


def _clean_kana(raw):
    cleaned = re.sub(r"[\s　・･]+", "", raw or "")
    if not cleaned or not re.fullmatch(r"[ぁ-ゖァ-ヶー]+", cleaned):
        return ""
    return readings._hiragana(cleaned)


def _filter_results(name, results):
    return {k: v for k, v in results.items() if k and len(k) <= len(name) * 4 + 1}


def _evidence_wikipedia(name):
    query = urlencode(dict(action="query", list="search", srsearch=name, format="json", srlimit=5))
    hits = json.loads(get("https://ja.wikipedia.org/w/api.php?" + query))["query"]["search"]
    pattern = _reading_pattern(name)
    results = {}
    pages = []
    for hit in hits:
        title = hit["title"]
        url = "https://ja.wikipedia.org/wiki/" + quote(title.replace(" ", "_"))
        snippet = html.unescape(re.sub("<[^>]*>", "", hit["snippet"]))
        if name not in re.sub(r"\s", "", snippet + title):
            continue
        pages.append((title, url))
        for reading in pattern.findall(snippet):
            k = _clean_kana(reading)
            if k:
                results[k] = url
    if not results and len(name) > 1:
        for title, url in pages[:3]:
            page = html.unescape(re.sub("<[^>]*>", "", get(url)))
            for reading in pattern.findall(page):
                k = _clean_kana(reading)
                if k:
                    results[k] = url
            if results:
                break
    return _filter_results(name, results)


def _evidence_bangumi(name):
    """Query Bangumi (api.bgm.tv) persons and characters APIs (domestic-accessible)."""
    norm_target = re.sub(r"\s+", "", name)
    results = {}
    for kind, page_prefix in (("persons", "https://bgm.tv/person/"), ("characters", "https://bgm.tv/character/")):
        payload = json.dumps({"keyword": name}).encode("utf-8")
        raw = get(
            f"https://api.bgm.tv/v0/search/{kind}",
            data=payload,
            headers={"Content-Type": "application/json"},
            timeout=6,
        )
        data = json.loads(raw).get("data") or []
        for item in data[:4]:
            item_id = item.get("id")
            if not item_id:
                continue
            names_on_card = {re.sub(r"\s+", "", str(item.get("name") or ""))}
            kana_candidates = []
            for entry in item.get("infobox") or []:
                key = str(entry.get("key") or "")
                val = entry.get("value")
                if key in ("纯假名", "假名", "平假名") and isinstance(val, str):
                    kana_candidates.append(val)
                elif key in ("日文名", "简体中文名", "姓名") and isinstance(val, str):
                    names_on_card.add(re.sub(r"\s+", "", val))
                elif key == "别名" and isinstance(val, list):
                    for sub in val:
                        if not isinstance(sub, dict):
                            continue
                        sk = str(sub.get("k") or "")
                        sv = str(sub.get("v") or "")
                        if sk in ("纯假名", "假名", "平假名"):
                            kana_candidates.append(sv)
                        elif sk in ("日文名", "简体中文名", "第二中文名", "其他名义"):
                            names_on_card.add(re.sub(r"\s+", "", sv))
            if norm_target not in names_on_card:
                continue
            url = f"{page_prefix}{item_id}"
            for raw_k in kana_candidates:
                k = _clean_kana(raw_k)
                if k:
                    results[k] = url
        if results:
            break
    return _filter_results(name, results)


def _evidence_moegirl(name):
    """Attempt direct page lookup on Moegirlpedia when reachable."""
    url = "https://mzh.moegirl.org.cn/" + quote(name)
    body = get(url, timeout=5)
    plain = html.unescape(re.sub("<[^>]*>", " ", body))
    pattern = _reading_pattern(name)
    results = {}
    for reading in pattern.findall(plain):
        k = _clean_kana(reading)
        if k:
            results[k] = url
    return _filter_results(name, results)


def _evidence_baidu(name):
    """Query Baidu Baike mobile page (domestic-accessible) for kana reading."""
    wap_url = "https://wapbaike.baidu.com/item/" + quote(name)
    public_url = "https://baike.baidu.com/item/" + quote(name)
    body = get(wap_url, timeout=6)
    plain = html.unescape(re.sub("<[^>]*>", " ", body))
    results = {}
    for reading in _reading_pattern(name).findall(plain):
        k = _clean_kana(reading)
        if k:
            results[k] = public_url
    if not results:
        # Also catch explicit infobox rows like "假名：たかもり なつみ" when page title matches
        if name in plain[:2500]:
            for m in re.finditer(r"(?:纯假名|平假名|假名|日文假名)\s*[：:\s]\s*([ぁ-ゖァ-ヶー][ぁ-ゖァ-ヶー 　・･]{1,24})", plain):
                k = _clean_kana(m.group(1))
                if k:
                    results[k] = public_url
                    break
    return _filter_results(name, results)


def source_label(url):
    if "wikipedia.org" in url:
        return "日语维基百科"
    if "bgm.tv" in url:
        return "Bangumi 番组计划"
    if "moegirl.org" in url:
        return "萌娘百科"
    if "baike.baidu.com" in url:
        return "百度百科"
    return "在线百科"


def evidence(name):
    """Query Japanese Wikipedia first; on network failure or miss, fall back to Bangumi -> Moegirl -> Baidu Baike."""
    global _WIKI_UNREACHABLE_UNTIL
    now = time.monotonic()
    last_error = None
    any_ok = False

    if now >= _WIKI_UNREACHABLE_UNTIL:
        try:
            wiki_res = _evidence_wikipedia(name)
            any_ok = True
            if wiki_res:
                return wiki_res
        except (OSError, ValueError, KeyError, TypeError) as exc:
            last_error = exc
            if isinstance(exc, OSError):
                _WIKI_UNREACHABLE_UNTIL = now + _WIKI_COOLDOWN_SEC

    for provider in (_evidence_bangumi, _evidence_moegirl, _evidence_baidu):
        try:
            res = provider(name)
            any_ok = True
            if res:
                return res
        except (OSError, ValueError, KeyError, TypeError) as exc:
            last_error = exc

    if not any_ok and last_error is not None:
        raise last_error
    return {}


def occurrences(lines, words, name):
    pattern = readings.re.compile(r"(?<!\p{Han})" + r"[ 　]*".join(map(re.escape, name)) + r"(?!\p{Han})")
    for row, body in lines.items():
        for match in pattern.finditer(body):
            group = [w for w in words if w.row == row and match.start() <= w.offset < match.end() and not w.base.isspace()]
            if "".join(w.base for w in group) == name:
                yield group


def one_difference(group, kana):
    # Never invent a surname/given-name split. Use only an unambiguous remainder.
    parts = [readings._hiragana(w.reading) for w in group]
    if "".join(parts) == kana:
        return []
    options = []
    for i, w in enumerate(group):
        before = "".join(parts[:i])
        after = "".join(parts[i + 1 :])
        if kana.startswith(before) and kana.endswith(after) and len(kana) > len(before) + len(after):
            middle = kana[len(before) : len(kana) - len(after)]
            if not any(not p for j, p in enumerate(parts) if j != i):
                options.append((w, middle))
    return options


def check_names(names, lines, words, report):
    output = []
    for i, name in enumerate(names):
        name = "".join(name.split())
        if not readings.HAN.fullmatch(name) or len(name) > 16:
            raise ValueError("请逐行输入歌词中的汉字姓名，每个姓名至多 16 字。")
        groups = list(occurrences(lines, words, name))
        if not groups:
            continue
        report(i / len(names), "联网查读音  " + name)
        try:
            sources = evidence(name)
            reason = "未找到明确读音" if not sources else "存在多种读音"
        except (OSError, ValueError, KeyError, TypeError):
            sources = {}
            reason = "查询失败，可稍后重试"
        for group in groups:
            if len(sources) != 1 or len(name) == 1:
                output.append(
                    Finding(
                        group[0].key,
                        name
                        + " · "
                        + ("单字署名需确认" if len(name) == 1 and sources else reason)
                        + (" · " + " / ".join(sources) if sources else ""),
                        url=next(iter(sources.values()), ""),
                    )
                )
                continue
            kana, url = next(iter(sources.items()))
            desc = f"{source_label(url)} · {name}（{kana}）"
            diff = one_difference(group, kana)
            if "".join(readings._hiragana(w.reading) for w in group) == kana:
                output.extend(Finding(w.key, desc, url=url, verified=True) for w in group)
            elif len(diff) == 1:
                w, middle = diff[0]
                exact = url.endswith("/" + quote(name)) or "bgm.tv/" in url
                output.append(Finding(w.key, desc, middle, url, auto=exact and len(group) == 1 and len(name) >= 3))
            else:
                output.append(Finding(group[0].key, desc + " · 请确认分字读音", url=url))
    return output
