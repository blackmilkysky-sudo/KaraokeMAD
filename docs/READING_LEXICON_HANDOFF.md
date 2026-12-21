# 个人读音词典与冲突检查（reading_lexicon）交接文档

> **当前状态**：已完成独立纯离线模块、CLI 与自动化单元测试（5/5 通过），默认严格只读且禁止写回 LRC，尚未接入主工作站第三步注音校对界面（由 Astra 负责接线）。本任务仅新增以下 3 个文件：
>
> - 模块与 CLI：[reading_lexicon.py](../reading_lexicon.py)
> - 自动化测试：[test_reading_lexicon.py](../test_reading_lexicon.py)
> - 本交接文档：[docs/READING_LEXICON_HANDOFF.md](READING_LEXICON_HANDOFF.md)

---

## 1. 公共接口、词典格式与命令行

### 1.1 个人词典 JSON 格式

支持直接传入词条数组或 `{"version": 1, "entries": [...]}`：

```json
{
  "version": 1,
  "entries": [
    {
      "surface": "夢見鳥",
      "kana": "ゆめみどり",
      "left_context": "",
      "right_context": "",
      "source": "官方歌词本",
      "note": "熟字训，整体读音不拆字"
    },
    {
      "surface": "空",
      "kana": "そら",
      "left_context": "青い",
      "right_context": "",
      "source": "个人积累",
      "note": "与 空っぽ(から) 区分"
    }
  ]
}
```

### 1.2 Python API

```python
import reading_lexicon as rl

val = rl.validate_lexicon(entries)         # 校验词条、报告冲突/重复/同形异读/重叠
sugs = rl.find_suggestions(lrc_text, entries)  # 仅返回只读建议列表，绝不改写 LRC
report = rl.analyze_lyrics(lrc_text, entries)  # 汇总词典校验与建议结果
```

### 1.3 可复制命令行

```powershell
.\runtime\python.exe -X utf8 reading_lexicon.py --help
.\runtime\python.exe -X utf8 reading_lexicon.py validate "D:\词典\my_lexicon.json"
.\runtime\python.exe -X utf8 reading_lexicon.py check "D:\词典\my_lexicon.json" "D:\本曲\歌词.lrc" --output "D:\本曲\reading_suggestions.json"
```

### 1.4 建议 JSON 输出示例

```json
{
  "line": 3,
  "offset": 4,
  "end": 7,
  "surface": "微睡み",
  "candidates": [
    {"kana": "まどろみ", "entry_index": 2, "left_context": "", "right_context": "", "source": "送假名", "note": ""}
  ],
  "status": "suggest",
  "adopted_kana": "まどろみ",
  "existing_reading": null,
  "alignment": [
    {"start": 0, "end": 2, "kanji": "微睡", "kana": "まどろ", "kind": "okurigana_aligned"}
  ],
  "reason": "命中词典唯一候选 · 来源：送假名"
}
```

---

## 2. 与当前读音系统的数据转换方式（供 Astra 接入参考）

1. **转换为 `readings.annotate(..., overrides=...)`（全局无语境汉字词覆盖）**：
   - 仅选取词典中 `left_context == ""`、`right_context == ""`、无同形冲突且 `readings.HAN.fullmatch(entry.surface)` 成立的条目，映射为 `{entry.surface: entry.kana}` 传给 `readings.annotate(text, mode, overrides=...)`。
2. **转换为 `ruby_positions.render(text, words, changes)`（按具体位置写入局部或时标限定 `@Ruby` / `@KMReading=`）**：
   - 对用户人工确认采纳的每条 `status == "suggest"`（或在 `ambiguous` 中人工选定候选后的条目）：
     - 若 `alignment` 为 `okurigana_aligned`（如 `微睡み` → 汉字段 `微睡` = `まどろ`），目标词键为 `(sug["line"], sug["offset"] + part["start"], part["kanji"]) -> part["kana"]`；
     - 若为 `whole_kanji` 或 `jukujikun_or_phrase`（如 `夢見鳥`），目标词键为 `(sug["line"], sug["offset"], sug["surface"]) -> chosen_kana`；
   - 将对应键传入 `ruby_positions.index_text(text, extra_bases=...)` 与 `ruby_positions.render(text, words, changes)` 即可自动生成时间段 `@RubyN=` 或位置 `@KMReading=`，无需破坏原有时间标签与已有人工注音。
3. **保护策略一致**：`find_suggestions()` 已复用 `ruby_positions.index_text()` 与 `readings.embedded_readings()`，凡已有人工 `@Ruby`（含时间范围）、`@KMReading=` 或 `[kana:]` 覆盖的区间一律返回 `status="skipped"` 并保留原读音。

---

## 3. 测试命令与结果

```powershell
.\runtime\python.exe -X utf8 -m unittest test_reading_lexicon -v
```

结果：**5 / 5 项通过（OK）**。

| 用例 | 覆盖内容 | 结果 |
| :--- | :--- | :--- |
| `test_lexicon_validation_conflicts_duplicates_and_overlaps` | 词典非法项、重复项、同语境冲突、长短词重叠报告 | PASS |
| `test_jukujikun_okurigana_halfwidth_space_interleaved_tags_and_repeats` | 熟字训长词优先、送假名汉字对齐、半角空格、穿插时标与副歌重复出现 | PASS |
| `test_existing_ruby_and_kana_header_protection` | 全局 `@Ruby`、时标范围 `@Ruby` 与 `[kana:]` 现有读音优先保护 | PASS |
| `test_context_priority_homograph_and_ambiguous_candidates` | 明确左右文优先、同形异读消歧、无语境歧义仅列候选不自动猜读 | PASS |
| `test_cli_check_validate_readonly_lrc_and_overwrite_guard` | CLI `validate`/`check`、中文/日文/方括号路径、LRC 字节只读与重名保护 | PASS |

---

## 4. 已知限制与建议接入位置

- 仅做纯离线字面与左右文匹配，不替代 `proofing.py` 的联网查证；对含异体字或跨行拆断的词组不会跨行匹配。
- 建议接入第三步 `qt_ui/pages.py` / `reading_dialog.py` 的「载入个人词典校对」入口，展示 `suggest` 与 `ambiguous` 供人工勾选后经 `ruby_positions.render()` 写回草稿。
