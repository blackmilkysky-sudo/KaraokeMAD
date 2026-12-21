# 歌紡ぎ（Utatsumugi）逐字打轴工作台、歌词检索与双注音同屏 · GPT 交接文档

> **交接目的**：本文档覆盖步骤 3（歌词检索 LRCLIB + 双注音同屏）与步骤 4（离线 CTC 自动逐字初稿 + 原创「音节织带」软件内手动调轴工作台）的完整技术架构、差异化设计红线与扩展点，供后续 GPT 无缝接手。

---

## 1. 核心模块清单

| 文件路径 | 职责 | 状态 |
| :--- | :--- | :--- |
| `auto_timing.py` | 逐字时间轴数据模型（`TimedDocument` / `TimedLine` / `TimedToken`）、LRC 解析与 `@Ruby` 无损写回、本地 `kaiwa-kana-ctc` 离线强制对齐（`auto_align_ctc`）、按摩尔数均分、波形起音吸附、整句/整曲平移及 JSON CLI | 已完成 |
| `timing_bridge.py` | **外部打轴软件桥接引擎与 Agent CLI**（StrangeUtaGame / SUG、Lin-K Lyrics、RhythmicaLyrics）：外部探测、`{原文||读音}` ↔ `@Ruby` 双向无损转换、`bridge_manifest.json` 交接包、`.sug` JSON 工程容错回读与一键启动 | 已完成 |
| `qt_ui/timing_editor.py` | 步骤 4 核心界面 `SyllableRibbonWorkbench`：原创**「单句聚焦音节织带」** + 顶栏 **`接入 SUG / Lin-K ▾`** 一键外部打轴桥接与 `.sug`/`.lrc` 回读 | 已完成 |
| `lyrics_search.py` | 开源合规在线歌词检索模块，基于 MIT 协议公开 API **LRCLIB**（`https://lrclib.net/api/search`），零爬虫/零破解加密，同步 LRC 优先排序，带独立 CLI | 已完成 |
| `dual_ruby.py` | 双注音同屏引擎：将任意编辑稿解析为三层结构（上平假名 + 中正文 + 下赫本式罗马音），实时响应 `@Ruby` 修改，并支持导出三层 ASS 字幕与三层对照 TXT | 已完成 |
| `qt_ui/lyrics_extras.py` | `DualRubyPreviewWidget`（三层对齐实时同屏渲染卡片，点击跳回编辑行）与 `LyricsSearchDialog`（LRCLIB 检索与预览弹窗） | 已完成 |

---

## 2. 逐字打轴的差异化设计红线（切勿照搬 RhythmicaLyrics 或 Lin-K / SUG）

后续 GPT 扩展步骤 4 时，**必须保持歌紡ぎ的原创交互范式**：
1. **不要做成音游式打点器**（不加 BASS 打击音效、不加音游连击/判定条、不抄 StrangeUtaGame 的全屏滚屏视图）。
2. **坚持「单句聚焦音节织带（Line-Focused Syllable Ribbon）」理念**：
   - 左侧列表只负责定位行与暴露状态（`已就绪` / `待复核` / `未打轴`）；
   - 右侧每次只把**当前这一句**放大呈现，上方直接对齐人声波形包络，下方是圆角胶囊音节块，靠**直接拖拽相邻胶囊间的竖条边界**即可毫秒微调；
   - 低置信度字（`confidence < 0.55` 且未手改）用琥珀色胶囊高亮，配合「AI 出初稿 → 只拖几下琥珀色边界 → 完成」实现极速收尾。
3. **外部打轴桥接（StrangeUtaGame / Lin-K Lyrics / RhythmicaLyrics）**：
   - 顶栏专设 **`接入 SUG / Lin-K ▾`** 按钮（以及 `timing_bridge.py` CLI），允许用户或 AI Agent 直接拉起本机安装的 **StrangeUtaGame (`StrangeUtaGame.exe`)**、**Lin-K Lyrics (`Lin-K Lyrics.exe` / `Karaoke Studio.exe`)** 或 **RhythmicaLyrics (`RhythmicaLyrics.exe`)**，并自动将 `@Ruby` 转为 `{原文||读音}` 交接包、完成后支持一键回读 `.sug` 工程文件或逐字 `.lrc`（且支持直接拖入 `.sug` 到主窗口）。
   - **合规红线**：仅通过外部可执行文件启动与开放文件格式交换对接，**严禁**将 GPL 第三方源码复制或打包进歌紡ぎ仓库。
4. **极简文案与 `!` 悬浮提示**：本页与歌词页均已遵循《[UI_DESIGN_STANDARD.md](./UI_DESIGN_STANDARD.md)》v1.1，所有快捷键指南与操作提示均收进标题/工具条旁的圆形 `!` (`InfoHint`)，后续扩展严禁回填常驻大段说明文字。

---

## 3. `auto_timing.py` 数据流与 CLI 规范

### 3.1 数据结构
- `TimedToken(text, start, end, kana, confidence, manual)`：每个字符（或音节单元）的时间与置信度；用户拖动/落点后 `manual = True`。
- `TimedLine(index, raw, tokens, anchor_start, anchor_end)`：保留行级时间锚点，供 CTC 对齐时做 DP 约束（若用户从 LRCLIB 搜到了行级同步 LRC，直接跑 CTC 逐字对齐会极准！）。
- `TimedDocument(lines, header_lines, trailing_rules, duration_sec)`：`trailing_rules` 完整保存 `@Ruby` 与 `@KMReading=` 规则，确保打轴导出绝不丢注音。

### 3.2 Agent CLI 调用
```powershell
# 1. 本地离线 CTC 自动逐字对齐
.\runtime\python.exe -X utf8 auto_timing.py align "歌词.lrc" "vocals.wav" --output "逐字轴.lrc"

# 2. 外部打轴软件桥接（StrangeUtaGame / Lin-K Lyrics / RhythmicaLyrics）
.\runtime\python.exe -X utf8 timing_bridge.py status
.\runtime\python.exe -X utf8 timing_bridge.py set-tool sug "D:\StrangeUtaGame\StrangeUtaGame.exe"
.\runtime\python.exe -X utf8 timing_bridge.py launch sug --lyrics "歌词.lrc" --audio "vocals.wav" --project "utatsumugi.project.json"
.\runtime\python.exe -X utf8 timing_bridge.py launch link --lyrics "歌词.lrc" --audio "vocals.wav" --project "utatsumugi.project.json"
.\runtime\python.exe -X utf8 timing_bridge.py import-result "打轴成品.sug" --project "utatsumugi.project.json"
```
- `launch` 命令会自动在同目录生成 `.utatsumugi_bridge_<tool>/` 交接包（含 `<歌名>_inline_ruby.txt`、`bridge_manifest.json`）；若目标软件未安装，会返回结构化 JSON（`needs_setup: true`、`download_url`、`bundle`），方便 Agent 引导用户安装或改用内置 CTC 工作台。
- `import-result` 同时支持 `.sug` JSON 工程、含 `{原文||读音}` 的扩展文本以及标准逐字 `.lrc`，自动保留原编辑稿的 `@Ruby` 规则并写回 `utatsumugi.project.json` 的 `timed_lrc` 字段。

### 3.3 后续 GPT 可在 `timing.auto_align` 槽位扩展的方向
- 接入多语种对齐（中/英/韩）或静音检测自动补行尾结束时间戳；
- 在 `_SyllableRibbonCanvas` 中支持「合并相邻两个音节为整词胶囊 / 拆分胶囊」（方便多字熟语或长音尾音调整）；
- 将逐字时间轴直接作为 `\kf` 卡拉 OK 标签写入 `dual_ruby.export_dual_ass()`，或注入步骤 6 的 AE 字幕层脚本。

---

## 4. 在线歌词检索（LRCLIB）合规边界

- 当前仅接入 **LRCLIB (`https://lrclib.net/api/search`)** 公开免费 API（MIT 开源社区库）。
- **严禁**未经授权接入需要逆向解密（如 KRC/QRC 私有加密）或绕过反爬/登录限制的商业音乐平台接口。
- CLI 用法：
  ```powershell
  .\runtime\python.exe -X utf8 lyrics_search.py "夏影" --limit 10
  ```

---

## 5. 双注音同屏（`dual_ruby.py` + `DualRubyPreviewWidget`）

- 实时三层对齐规则：
  - **上层（假名）**：优先读取文本中的 `@Ruby` 自定义覆盖（绿色高亮），其余汉字由 `Janome + pykakasi` 自动补全（冰蓝高亮）；可选开关「假名上方亦显示注音」。
  - **中层（正文）**：原始歌词文字。
  - **下层（罗马音）**：基于上层最终确认的读音实时转赫本式罗马音，因此修改任意 `@Ruby` 时上假名与下罗马音**同步联动更新**。
- 已支持直接导出：
  - **双注音三层 ASS 字幕（`.ass`）**：内置 `Main`、`Kana`、`Romaji` 三套样式。
  - **双注音三层对照文本（`.txt`）**。
- 后续 GPT 可扩展：罗马音大写/长音规则（`ou` vs `ō`）选项，以及直接把双注音坐标映射回 `.n3proj` 或 AE 字幕脚本。

---

## 6. 回归测试命令

```powershell
.\runtime\python.exe -X utf8 -m unittest test_proofing.py test_ruby_positions.py test_workflow_and_mad.py -v
```
