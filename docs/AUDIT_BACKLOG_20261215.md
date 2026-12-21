# 歌紡ぎ · 2026-12-15 巡检缺口与优化清单（交接）

> 本文由 2026-12-15 晚对照 `docs/ROADMAP.md`、各模块交接文档与当前源码逐项核查整理。本轮仅落地**第 3 类明确小缺陷、UI 规范债与《使用说明》同步**，所有大项开发与重构均记录于下方 Backlog，供后续接手按优先级推进。

---

## 一、本轮已落地修复与文档同步（2026-12-15 晚）

1. **第 1 步「单曲自动工作流」GUI 放行人工核对断点 & 消除原生方框（`qt_ui/workflow_tools.py`）**：
   - `Runner` 弹窗 4 个选项由原生 `QCheckBox` 替换为标准胶囊 `ToggleSwitch`（全站 `qt_ui/*.py` 现已彻底零原生 `QCheckBox`）。
   - 新增 `needs_review_confirmation(path)`，并在 `resume_checked(..., confirm_review=False)` 与 `Runner.launch("resume")` 中支持自动检测 `human_review.status == "awaiting_confirmation"`，弹窗确认已完成人工核对后向 `song_runner.resume_song` 传递 `params_override={"review_confirmed": True}`（取消则安全中止恢复）。
2. **第 3 步两套词典打通与语境词典勾选回写（`qt_ui/workflow_tools.py`、`qt_ui/lyrics_extras.py`、`qt_ui/pages.py`）**：
   - `workflow_tools.lexicon(page)` 升级为 `LexiconReport(Report)`（完全向后兼容 `Report` 测试与只读查看契约），新增「勾选回写」页签：用 `ToggleSwitch` 勾选 `suggest` / `ambiguous` 词条（多候选支持下拉选读音），调用 `apply_lexicon_suggestions()`（走 `ruby_positions.render` 并尊重送假名对齐），通过 `_replace_editor_text_undoable` 原子写回编辑器，支持 `Ctrl+Z` 一步撤回。
   - 工具菜单新增「用个人词典校对当前歌词」（`workflow_tools.lexicon_from_personal`），无需先导出外部 JSON 即可一键校验并勾选回写。
   - 第 3 步右栏行内改音条新增 **「存入词典」** 按钮（`RubyProofreadingWidget.save_selected_to_dict`），自动规范化片假名→平假名并将当前 `汉字=平假名` 写入跨歌曲个人词典。
   - `PersonalDictDialog` 新增 **「导入 JSON…」** 与 **「导出校对 JSON…」**，实现 `汉字=平假名` 个人词典与 `reading_lexicon` JSON（对象列表 / `entries` / 简单键值）双向互转（导入时自动跳过带左右文语境或非纯汉字词条并汇报计数）。
3. **弹窗主题视觉与 Windows 深浅色标题栏统一（`qt_ui/theme.py`）**：
   - `build_stylesheet()` 补充全局 `QDialog` 渐变画布底色，消除部分工具弹窗底色发灰问题。
   - 新增 `apply_dialog_chrome()` 与自动挂载到 `QApplication` 的 `_DialogChromeFilter`：在 Windows 桌面平台下自动为全部 17+ 个 `QDialog` 同步 `DWMWA_USE_IMMERSIVE_DARK_MODE`、Win11 圆角与 `DWMWA_CAPTION_COLOR`（匹配 `bg_canvas_top`），并在切日/夜/跟随系统主题时实时刷新所有可见弹窗；在 `offscreen` / 非 Windows 环境安全跳过。
4. **修复 `n3_model.py` 导入纯正文 `.n3proj` 读音档位恒为 `"kana"` 的 Bug（`n3_model.py:1072-1097`）**：
   - `load_n3proj` 同时检查 `AtTagsForSave` 中的 `@Ruby` 与 `LineInfos[*].LyricsCharInfos[*].IsRuby`；若二者均不存在则准确返回 `reading="none"`（修复原先 `"kana" if has_ruby else "kana"` 恒真笔误）。
5. **同步维护根目录 `使用说明.md`**：
   - 由旧版 Tkinter 歌词助手说明全面更新为当前 7 步 PySide6 歌紡ぎ工作站说明，覆盖 NicoKara 渐变双描边引擎、第 5 步三页签与三轨热切换试听、第 7 步引擎切换、本机 NLE 软件调用、全局跨页自动流转、统一撤回/重做、双词典打通与最新常用 CLI 命令。
6. **回归测试验证**：
   - `test_workflow_fixes.py` 新增回归测试覆盖 `.n3proj` 读音判定、`Runner` `ToggleSwitch` 与核对放行、第 3 步词典勾选回写与互转、弹窗 QSS/DWM 标题栏同步，以及下方 12/16 轻量渲染/交互优化。

### 2026-12-16 轻量优化与新功能追加（已落地，详见 [HANDOFF_20261216_MULTILANG_MARQUEE_NLE.md](HANDOFF_20261216_MULTILANG_MARQUEE_NLE.md)）
- **第 7 步 NicoKara 模式声部签名过期弹窗提醒**（`qt_ui/karaoke_studio.py`）：歌词变动导致 `singer_roles` 签名失效时不再静默置 `None`，改与 ASS 模式一致弹窗确认后再继续或中止。
- **第 5 步合并单次持久化 + 均匀背景预览抽帧**（`qt_ui/karaoke_studio.py`）：`nico_config(persist=True)` 合并 `nicokara_studio` 与 `ass_style` 为单次 `ctx.update` 并按指纹跳过重复写盘；预览播放背景帧改为均匀 `0.75s` 节拍，消除原 `int(cur*2)%3==0` 连跳两帧卡顿。
- **`nico_renderer.py` 精确有理帧率、静态帧缓存、惰性渲染、ROI 裁剪管道、非阻塞取消、TrueType `cmap` 韩/中离屏字体回退与透明 Alpha `.mov` 导出**：
  - `_canonical_fps()` 将 `23.98 / 29.97 / 59.94` 吸附为精确有理帧率（`24000/1001` 等）并直传 FFmpeg `-r`，消除长曲尾端漂移。
  - `NicoFrameCompositor` 改为按需惰性构建当前可见行 `LinePlate`（`plates` 属性保持向后兼容），复用单张底板并缓存连续静止帧 RGBA 字节。
  - `compute_roi_band()` + `render_overlay_roi_rgba_bytes()` 在全片烧录时仅渲染并向 FFmpeg 管道传输字幕+提示点所在的偶数对齐 ROI 条带（`overlay=0:{roi_y}`），像素与全帧完全一致且削减 ~70% 管道流量。
  - `render_video_subprocess` 改用独立 `stdout` 读线程 + `Queue(timeout=0.15)`，点击取消 ≤150ms 即可立即中断子进程。
  - 新增 `fontTools` `cmap` 真字形检测（缺韩语谚文/简体汉字自动回退 `Malgun Gothic` / `Microsoft YaHei UI`）与 `render_alpha_overlay_mov`（`qtrle/argb` 透明字幕轨）。
- **第 4 步音节时间轴相邻句预览、上方专属调时与资源管理器式框选多选**（`qt_ui/timing_editor.py`）：可视窗口内相邻句半透明预览与点击直跳；时间调节严格限定于上方标尺/波形区，下方空白处拖框多选音节并支持整体平移/微调/范围均分与起音吸附。
- **第 5 步自定义 NicoKara 预设管理**（`qt_ui/karaoke_studio.py`）：样式预设栏新增「管理 ▾」菜单，支持复制为新预设、重命名与删除预设（至少保留 1 套）并即时持久化。
- **中 / 英 / 韩多语种自动对齐 + 韩语汉谚混写汉字上方谚文标注与韩语现行罗马字**（`korean_lang.py`、`multilang_align.py`、`readings.py`、`dual_ruby.py`、`ass_ruby.py`、`auto_timing.py`、第 3/4 步 UI）。
- **PR / AE 剪辑工程与字幕图层自动合并**（`nle_merge.py`、第 6/7 步 UI）：一键生成统一 AE 合并脚本（`MASTER 60fps` 自动叠入可编辑字幕合成）与 PR 合并包（FCP7 XML 含歌词标记与可选 V2 透明 Alpha `.mov` 字幕轨 + SRT + Dynamic Link 伴随脚本）。
- **第 7 步「打开投稿页」浏览器快捷跳转**（`qt_ui/karaoke_studio.py`）：默认跳转 B 站创作中心投稿后台，内置 B 站 / YouTube Studio / Niconico 预设与自定义网址持久化。

---

## 二、尚未开发的新功能 Backlog（按阶段）

| 阶段 | 未开发功能 | 现状与预留位置 |
|---|---|---|
| 1 工程与环境 | ~~**批量建歌与字幕样式模板复用**~~ | 12 月 17 日已接到「自动与自检 → 批量建歌」。只创建每首独立工程，不复制源文件或批量运行打轴、分离、成片；后者待做。 |
| 2 伴奏分离 | **BS-RoFormer / Mel-Band RoFormer 等新一代分离模型** | 目前内置 UVR MDX-Net + `KARA_2` + `Reverb_HQ`；`qt_ui/pages.py` `audio.advanced_separation` 仍是 `SlotPlaceholder`。 |
| 4 逐字打轴 | ~~**多语种自动对齐（中 / 英 / 韩等）**~~ | 已于 2026-12-16 落地（`korean_lang.py` + `multilang_align.py` + `auto_timing.py`，支持中/英/韩/日离线对齐与韩语汉谚混写上方谚文/现行罗马字；后续可按需接入大型原生多语种 ONNX 模型）。 |
| 5 字幕与样式 | **局部重唱真分轨（多轨道同时扫色）** | 已有整行分色与同行括号和声换色（`inline_harmony_role`），尚未实现同一时段双轨不同唱词并行排版与扫色。 |
| 5 字幕与样式 | **`.n3proj` 导出写入多人声部 / 括号和声** | `n3_model.py`（`_build_line_infos`）全曲共用单个 `font_index`，尚未把 `singer_roles` 映射进 `.n3proj` 多画刷。 |
| 5 字幕与样式 | ~~**自定义 NicoKara 预设管理（新建/复制/重命名/删除）**~~ | 已于 2026-12-16 落地（`qt_ui/karaoke_studio.py` 预设栏「管理 ▾」菜单）。 |
| 5 / 6 互通 | ~~**PR / AE 剪辑工程与字幕图层自动合并**~~ | 已于 2026-12-16 落地（`nle_merge.py` + 第 6/7 步 UI，支持 AE 统一合成与 PR FCP7 XML V2 透明字幕轨 `.mov`/歌词标记/SRT；待真机 Adobe 回放验收）。 |

> **明确暂缓（Roadmap 范围外）**：自研 GPU 特效引擎、音游式打轴编辑器、视频平台投稿后台。

---

## 三、待完成的真实环境 / 整曲实测验收项

- **异机便携环境与 GPU 实测**：在无 Python / 无 VC++ / 纯核显或 NVIDIA CUDA 显卡的干净 Windows 机实测便携包、`portable_check.py`、CUDA 推理与 GPU 故障回退、跨机清单重连。
- **跨 Agent 宿主实测**：在 Codex、Antigravity、DeepSeek Harness 中逐一实测安装、命令行调度及强制人工核对门禁拉窗流程。
- **第 2 步真歌听检**：不同母带（CD vs TV-size / Live / 长前奏）听检 `backing_vocals.py` 主唱残留/和声误删，大样本标定 `audio_drift.py`。
- **第 4 步真歌评估**：多首真实歌曲评估长音、重唱、长间奏下 `kaiwa-kana-ctc` 准确率与置信度阈值。
- **第 5 步真机验收**：在真实 After Effects 中验收 `ae_lyrics.py`（PostScript 字体映射、`sourceRectAtTime` 蒙版居中精度、线性/定格关键帧、振假名基线、撤销组）；实测整曲 1080p60 `nico_renderer.py` 耗时与视觉效果，以及更多冷门字体回退。
- **第 6 步跨作品复测**：用《夢見鳥の恋》以外的作品复测远景/角色/意象准确率；用真实 23.976→60fps 导出成片复测 `transition_qc.py`。
- **第 7 步整曲三版验收**：在允许渲染的整曲项目上一次性交付 On / Off / Backing Vocals 三版，核查尾帧、音画偏移与 MKV/MP4 组合。

---

## 四、已定位但暂缓的大项优化（供后续迭代）

### 4.1 新 NicoKara 引擎与周边工具链打通（高优先）
1. ~~**`song_runner.py` 接入 NicoKara 渲染引擎与无模板 `.n3proj`**~~：12 月 17 日已接通。第 1 步可选生成原生工程，CLI 显式选择内置 Nico 成片；复用已保存的 `nicokara_studio`。内置成片支持现有声部覆盖，但外部 `.n3proj` 写回仍限于基础兼容；严格门禁不会把 ASS 的像素报告当成 Nico 验收。
2. **`style_presets.py` + `qt_ui/workflow_tools.py` 扩展支持 `nicokara_studio`**：目前样式预设导入导出仅保存 `ass_style` + `singer_roles`，会丢失 6 组渐变画刷、双描边、阴影和独立振假名/罗马字设置。
3. **`subtitle_pixels.py` & `ae_lyrics.py` 对齐新引擎样式**：`subtitle_pixels.py` 仅抽检 libass 输出，暂不能校验 NicoKara 引擎渲染是否超宽/裁切；`ae_lyrics.py` 仅读 `karaoke.Style`。
4. ~~**第 7 步 NicoKara 模式声部签名过期提示**~~：已于 2026-12-16 落地。

### 4.2 性能与渲染精度优化（高优先）
1. **`nico_renderer.py` 可选硬件编码**：
   - 已落地：惰性可见行渲染、单帧底板复用、连续静止帧字节缓存、ROI 条带裁剪管道传输（`overlay=0:{roi_y}`）、NTSC 精确有理帧率与非阻塞取消。
   - 待做：可选硬件编码器（NVENC / QSV / AMF）。
2. **第 5 步背景视频流预览**（`qt_ui/karaoke_studio.py`）：
   - 已落地：`nico_config` 合并单次写盘与指纹去重、背景预览均匀 `0.75s` 抽帧、惰性可见行渲染。
   - 待做：背景视频改为轻量连续解码队列。
4. **第 6 步 MAD 视觉推理 GPU 加速**已于 12 月 18 日接入。人脸和文字检测复用 `ort_backend.py`，已实测 DirectML 及手动 CPU。量化 CLIP 继续使用 CPU，CUDA 和其他设备待验。详见 [ROADMAP](ROADMAP.md)。

### 4.3 架构与可维护性债（中低优先）
- **巨型单文件拆分**：`song_runner.py`（2515 行）、`qt_ui/shot_review.py`（2639 行）、`qt_ui/cue_review.py`（2323 行）、`qt_ui/pages.py`（1938 行）、`qt_ui/mad_editor.py`（1872 行）体量偏大，建议按子职责拆模块。
- **旧版 Tkinter 壳收敛**：`app.py`、`workflow_steps.py`、`studio_shell.py`、`ui_theme.py`、`mad/editor_view.py` 等约 275 KB 兼容壳已与 Qt 主站功能脱节，待确认无旧入口依赖后再决定冻结或归档。
- **全弹窗自定义无边框化（可选）**：本轮已通过 `qt_ui/theme.py` 为所有 `QDialog` 统一同步深浅色 DWM 标题栏与圆角；若未来追求 100% 与主窗一致的自定义无边框顶栏，可再统一抽出 `FramelessDialog` 基类迁移。
