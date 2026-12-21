# 歌紡ぎ · 词典候选 CTC 听音校对 & 全局设置界面交接文档（2026-12-16）

> **当前状态**：已完成 `singing.py` 多源离线词典 + CTC 打分升级与全局「偏好设置」Qt 弹窗（默认保存位置、常规默认值、外部软件路径），全离线零额度运行、完全向后兼容所有既有 GUI（Qt / Tk）与 CLI 入口。
>
> **本次变更文件**：
> - 听音与词典 CTC 核心：[singing.py](../singing.py)
> - 全局设置状态与路径解析：[workflow_state.py](../workflow_state.py)
> - 原生 Qt 偏好设置弹窗：[qt_ui/settings_dialog.py](../qt_ui/settings_dialog.py)
> - 界面入口与默认值接线：[qt_ui/shell.py](../qt_ui/shell.py)、[qt_ui/pages.py](../qt_ui/pages.py)、[qt_ui/karaoke_studio.py](../qt_ui/karaoke_studio.py)、[qt_ui/timing_editor.py](../qt_ui/timing_editor.py)
> - 单元测试：[test_proofing.py](../test_proofing.py)、[test_settings.py](../test_settings.py)
> - 路线图索引：[docs/ROADMAP.md](ROADMAP.md)
> - 本交接文档：[docs/HANDOFF_20261216_CTC_LEXICON_SCORING.md](HANDOFF_20261216_CTC_LEXICON_SCORING.md)

---

## 1. 背景与改造目标

此前 `singing.py` 的听音校对存在两大瓶颈：
1. **候选词表过窄**：仅硬编码了 `ALTERNATES` 中的 19 个常见多音词，大量常见多音汉字（如 `風: かぜ/ふう`、`白銀: しろがね/はくぎん`、`泡沫: うたかた/ほうまつ`、`一時: いちじ/ひととき`、`行く: い/ゆ`）无法参与匹配。
2. **仅做贪心字符串比对**：`recognise()` 跑完 `kaiwa-kana-ctc` 后立即对 `logits` 取 `argmax` 并丢弃完整概率矩阵。一旦唱腔导致单个辅音/元音贪心误识（例如 `しろがね` 两遍分别被贪心听成 `しらがね` / `しろかね`），原有逻辑完全无法对齐词典候选。

本次改造在不增加模型推理次数、不引入额外模型或外网依赖的前提下，将听音校对升级为 **「多源离线词典候选生成 + 歌唱感知 CTC 前向对数概率打分」**。

---

## 2. 核心实现详解（`singing.py`）

### 2.1 帧级对数概率保留与切片（`FrameLogProbs` / `recognise_frames`）
- 保留原 `recognise(samples, report, passes=2)` 签名与返回值完全不变（确保 `auto_timing.py` 等调用方零改动）。
- 新增 `recognise_frames(samples, report, passes=2)`：在既有两遍错位滑窗 ONNX 推理中顺手保留每帧 `log_softmax` 矩阵并按 `[low, end)` 无缝拼接为全曲 `FrameLogProbs(log_probs, frame_sec, total_sec)`（`float32`，5 分钟双遍约占 10 MB 内存，函数返回即释放）。
- 静音跳过片段自动填补等价空白帧（`[PAD]` 占优），确保整曲时间轴与帧索引严格对齐。

### 2.2 五层离线多源词典候选生成（`dictionary_candidates`）
候选按可信度严格分为 **Tier-1（`trusted`，满足高置信门限时允许自动修正）** 与 **Tier-2（`extended`，仅推入待核对队列提供一键「采用候选」，绝不盲目自动覆盖）**：

| 层级 | 来源 | 说明 |
| :--- | :--- | :--- |
| Tier-1 | 扩充版歌词异读/当て字表 `ALTERNATES` | 从 19 词扩充至 **140 个**日歌高频多音词与常见意译借字（时间/自然/人称/情感/颜色/方位等） |
| Tier-1 | `Janome` IPAdic 通用词条直查（`_janome_surface_readings`） | 直查 `sys_dic.lookup()`，仅取 `base_form == surface` 且非 `名詞,固有名詞` 的规范词典读音，自动过滤动词残干与人名/地名 |
| Tier-1 | 送假名感知词干对齐 | 结合该行右侧紧邻假名 `right_context[:4]`，组合 `surface + tail[:k]` 查 `Janome` 并经 `readings._align` 剥离送假名（如 `行 + く → 行く → い / ゆ`、`開 + く → ひら / あ`） |
| Tier-1 | 本曲已有变体 + 用户个人词典（`extra_lexicon`） + `pykakasi` 主回退 | 自动兼容 `{surface: kana}` 字典与 `reading_lexicon.py` 的 `{"entries": [...]}` 格式；`run()` 默认读取 `lyric_files.load_preferences().get('dictionary')` |
| Tier-2 | 内置 `pykakasi.kanji.Kanwa` 全量多读音 + `Janome` 固有名词读音 | 零额外下载即可覆盖数万条汉字多读音与人名/地名异读（每词上限 16 条，按词典顺位截取），确保如 `一人 → かずと` 等人名读音只做建议而不误改 |

### 2.3 歌唱感知 CTC 前向概率打分（`ctc_log_prob` / `score_kana_window` / `score_unit_candidates`）
- **OpenJTalk 发音变体适配（`spoken_variants`）**：`kaiwa-kana-ctc` 训练集由 OpenJTalk 标注，长音常输出 `ー`（如 `きょう → きょー`、`ほんとう → ほんとー`）。打分时自动在原假名与长音化变体中取最大对数似然。
- **歌唱拖音容忍（`ctc_log_prob`）**：
  - 使用向量化 NumPy `float64` 精确计算 CTC Forward 对数概率，单次候选打分实测 **~0.5 ms**；
  - 将词分隔符 `|` 与空白 `[PAD]` 合并为等效空白；
  - 进入任意音节状态**必须**命中该假名本身（防止拿长音符号凭空伪造音节），但停留在带元音假名状态的自循环允许以微小惩罚（`sustain_penalty = 0.25`）继续接收 `ー`，避免歌声长音拖拍导致误判。
- **上下文锚定窗口（`_extract_window`）**：将汉字词与其前后同行的已对齐假名锚点 `(ctx_l, ctx_r)` 一起在完全相同的帧切片 `lp_win` 上对所有候选与当前读音作等长窗口对比。
- **防误伤双重守卫（`fit_loss` 与 `heard_gap`）**：
  - **`fit_loss`（相对声学上界失配率）**：`(ceiling - best_score) / active_frames`，其中 `ceiling = lp_win.max(axis=1).sum()`、`active_frames` 为非空白活跃帧数。防止“词典里没有真读音时，较短候选仅因少挨几次罚分而虚假胜出”。
  - **`heard_gap`（与贪心原始听音的似然差）**：若模型自由听出的原始序列 `heard` 在同一窗口上的 CTC 得分反超最优词典候选超过阈值（`> 3.5` 禁止自动改，`> 5.0` 禁止强塞词典建议），则判定为**词典外创意当て字**（如 `地球` 唱作 `ふるさと`），原样保留 `heard` 进待核对列表。

### 2.4 分级决策阈值（`compare`）
- **高置信自动修正（`Finding(..., auto=True)`）**：
  - **CTC 双遍高置信路径**：两遍均有效且双侧边界受控、两遍胜出候选一致且属于 Tier-1 `trusted`、`len(cand) >= 2` 且不含 `ー`、`min_margin >= 4.5`、`min_norm_margin >= 0.12`、`min_best_avg_lp >= -2.6`、`max_fit_loss <= 1.8`、`max_heard_gap <= 3.5`。
  - **贪心双遍路径**：保留原有严格稳定性判定，并增加 CTC 反向否决保护（若 CTC 显示原读音反而明显高于贪心词，取消自动改音）。
- **推入待核对并填充「采用候选」（`Finding(..., auto=False, kana=best_cand)`）**：
  - 两遍一致胜出（含 Tier-2 候选或 1 字送假名词干如 `行 → ゆ`），满足 `min_best_avg_lp >= -3.2`、`max_fit_loss <= 2.6`、`max_heard_gap <= 5.0`，且有界窗口 `min_margin >= 2.2 / norm >= 0.06`（无界窗口 `3.5 / 0.09`）。
- **未命中词典候选时**：沿用原有贪心听音疑点提示逻辑，确保词典外当て字不漏报。

---

## 3. 验证命令与测试结果

### 3.1 单元测试与回归套件
```powershell
.\runtime\python.exe -X utf8 -m unittest test_proofing -v
.\runtime\python.exe -X utf8 -m unittest test_proofing test_ruby_positions test_reading_lexicon test_workflow_fixes test_workflow_and_mad -v
```
- `test_proofing`：**8 / 8 项通过（OK）**
  - `test_two_occurrences`：旧版无帧概率调用完全兼容
  - `test_dictionary_candidates_multisource`：验证 `Janome`、`ALTERNATES`、送假名词干对齐（`行く → い/ゆ`）、Tier-2 隔离（`一人 → かずと` 不入 `trusted`）、个人词典及 `reading_lexicon` JSON 注入
  - `test_ctc_log_prob_and_spoken_variants`：验证 OpenJTalk 长音变体（`きょう/きょー`、`ほんとう/ほんとー`）与歌唱拖音 `ー` 下的 CTC 打分排序
  - `test_ctc_scoring_recovers_garbled_greedy_and_respects_tiers`：验证贪心解码有噪声（`しらがね`/`しろかね`）时 CTC 仍准确恢复 `白銀 → しろがね` 并自动修正
  - `test_ctc_scoring_extended_tier_and_okurigana_never_blindly_autofix`：验证 Tier-2 人名读音（`一人 → かずと`）与 1 字送假名词干（`行く → ゆ`）只推建议不自动覆盖，且正确读音（`風 = かぜ`）零误报
  - `test_out_of_dict_ateji_still_flagged`：验证词典外当て字（`地球` 唱作 `ふるさと`）不被较短词典候选 `ほし` 误吞，准确保留 `ふるさと` 供人工确认
- 联合回归套件（含 `test_ruby_positions`、`test_reading_lexicon`、`test_workflow_fixes`、`test_workflow_and_mad`）：**49 / 49 项通过（OK）**。

### 3.2 真实 ONNX 模型冒烟验证
- 使用本机 `models/model.int8.onnx`（`kaiwa-kana-ctc`）对 1.5s 16kHz 音频实测 `recognise_frames(..., passes=2)`：
  - 输出双遍矩阵形状 `[(74, 85), (74, 85)]`，帧长 `0.0203s`，数值全部有限；
  - 单次 `score_kana_window` 耗时 **0.54 ms**。

---

## 4. 全局偏好设置界面与统一配置（`workflow_state.py` + `qt_ui/settings_dialog.py`）

### 4.1 入口与快捷键
- 主窗口左侧导航栏左下角（主题按钮右侧）新增 **`⚙ 设置`** 按钮；
- 左上角 `快捷模式 ▾` 菜单新增 **`偏好设置…`**；
- 支持全局快捷键 **`Ctrl+,`** 一键呼出。

### 4.2 统一存储与三个分页
所有选项原子写入既有的 `%LOCALAPPDATA%\Utatsumugi\settings.json`（`app_settings` 字段，并自动同步顶层 `theme_mode` / `upload_url` / `lyrics_folder` / `tool_paths`，绝不破坏用户 `dictionary` 与 `recent_projects`）：

1. **保存位置**：
   - `default_project_root`（新建/打开单曲工程默认根目录，无打开工程时亦作为默认工作目录）；
   - `default_audio_output_dir`（第 2 步伴奏与和声分离默认输出目录）；
   - `default_lyrics_dir`（第 3 步歌词与第 4 步逐字轴打开/另存默认目录）；
   - `default_export_dir`（第 5/7 步与新建工程默认导出根目录；新建工程默认按 `<default_export_dir>/<曲目目录名>` 隔离）；
   - `default_lexicon_file`（可选默认个人词典 JSON，`singing.run()` 会自动合并载入参与 CTC 候选打分）。
2. **常规与默认项**：
   - 外观主题（`system` / `light` / `dark`，保存后即时切换 `THEME.set_mode`）；
   - 启动默认进入步骤（未传 `--step` 时生效）；
   - 默认分离设备（`auto` / `cuda` / `directml` / `cpu`）、默认歌词语种（`auto` / `ja` / `ko` / `zh` / `en`）；
   - **听音校对高置信自动修正开关（`ctc_auto_fix`）**：关闭时全部听音发现仅入待核对列表由人工确认；
   - 第 7 步默认视频容器（`mkv` / `mp4`）、默认字幕引擎（`nico` / `ass` / `none`）与默认投稿页网址（支持常用预设一键填入）。
3. **外部软件**：
   - 集中配置与查看 `TOOL_SPECS` 全部 8 个外部软件（SUG、Lin-K、Rhythmica、NicoKara 3、AE、PR、DaVinci、Audition）的可执行路径与探测状态。

### 4.3 路径解析规则（`workflow_state.default_save_dir`）
- 已有工程单独保存的路径（如项目 `export_dir`、第 7 步 `delivery_dir`）始终优先于全局默认设置；留空全局目录时完全维持原随源目录行为。

### 4.4 单元测试命令与结果
```powershell
.\runtime\python.exe -X utf8 -m unittest test_settings test_proofing -v
```
- `test_settings` + `test_proofing`：**10 / 10 项通过（OK）**。

---

## 5. 后续可继续优化方向

1. **真实日歌抽样校准阈值**：用 5～10 首带人声分离（`vocals.wav`）的真实动漫歌 / Vocaloid / 抒情慢歌实测 `min_margin`（4.5 / 2.2）与 `fit_loss`（1.8 / 2.6）的召回率与误报率，按需微调。
2. **第 3 步词典页联动默认词典 JSON**：目前 `singing.run()` 已自动读取 `default_lexicon_file`，后续也可在第 3 步个人词典校对弹窗默认预填该 JSON 路径。
3. **声学候选详情展示（可选 UI 增强）**：`CtcScoreResult.scores` 已保留 Top 候选得分，后续如需在 Qt 校对台展示“前 3 个词典候选及声学分差”供多选，可直接从 `singing.score_unit_candidates` 透出。
