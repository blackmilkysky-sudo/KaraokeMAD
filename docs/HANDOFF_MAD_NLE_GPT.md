# 歌紡ぎ（Utatsumugi）轻量化 MAD 剪辑器 & 跨 NLE 工程互通 · GPT 交接文档

> 文件夹选材、图文混剪、Agent 确认弹窗和直接导出 MP4 见 [操作与命令](MAD_FOLDER_AGENT.md)。

### 2026-12-18 交接补充

当前顺序以 [ROADMAP](ROADMAP.md) 顶部为准。第六步叠化时长与可用源帧由 `mad/transition_timing.py` 计算，AE 两条导出路线共用 `mad/interchange.py` 中的 `ae_video_plan` 与 `kmBuildVideo`。有余量时用原速或 Stretch，余量不足时改用 Time Remap 的线性关键帧。新建 AE 工程后保留 `KM_DISSOLVE` 图层备注，用 `mad/AE_export_ir.jsx` 从 MASTER 导回。手工改动入出点、嵌套结构或时间曲线后请逐镜核对。

下轮用本地测试目录（`20261218-adobe-dissolve/验收记录.md`）的 `solid` 红蓝样和 `exports` 运动样分别实测。PR 读 XML 后应保持 0、96、168 帧切点，叠化区间为 [96,104)。AE 的 CUT 按序列时钟，MASTER 按 60fps，需分别检查。工作站内回读、旧 PR 原生 XML 和模拟图层都不能替代新脚本实机出片。按 [Agent 工作流](AGENT_WORKFLOW.md) 的外部软件约定执行。

> **品牌命名说明**：本项目已正式命名为 **`歌紡ぎ / うたつむぎ（Utatsumugi）`**（原工作名 `KaraokeMAD`）。统一时间轴 Schema 已更新为 `utatsumugi.timeline.v1`，同时完全向下兼容读取旧版 `karaokemad.timeline.v1` 与 `timeline.json`。
>
> **交接目的**：步骤 6「MAD 轻剪辑工作台」已完成核心引擎、统一中间工程格式（IR）、波形对齐与响度匹配、跨软件工程双向互通（PR / AE / 达芬奇 / AU / EDL）、Agent 原子编辑 CLI 以及简洁的桌面多轨剪辑 UI。本文档供后续 GPT 接手迭代，并供任何 AI Agent 直接操作 MAD 工程。

---

## 1. 模块地图与核心设计原则

> **核心设计原则：简洁优先（Minimal NLE） + Agent-First IR + 跨软件零锁死**
> 不追求把轻剪辑器做成笨重的全功能达芬奇/PR 替代品；界面仅保留**高频刚需剪辑操作**（预览播放、逐帧微调、切割、波纹/卷动修剪、源帧滑移、换镜、效果切换、标记、音轨对齐/LUFS/AU 同步），重度调色与合成通过标准工程文件无缝交给 PR / AE / 达芬奇 / AU 完成。

| 文件路径 | 职责 |
| :--- | :--- |
| `mad/project_ir.py` | 统一开放工程中间层 `utatsumugi.timeline.v1`（`mad_project.json`，向下兼容 `karaokemad.timeline.v1` 与旧版 `timeline.json`）、可撤销 `TimelineSession` 与 17 种原子编辑操作 `apply_op()` |
| `mad/audio_tools.py` | 波形峰值缓存提取、混合 PCM + 400Hz 包络 FFT 互相关波形对齐、FFmpeg `ebur128` 响度（LUFS / True Peak）测量与 `-1.0 dBTP` 防削波增益计算、多轨混音 `winsound` 异步预览播放 |
| `mad/interchange.py` | 跨软件工程导出与导入引擎：PR/达芬奇 FCP7 XML (`.xml`)、达芬奇 FCPXML 1.10 (`.fcpxml`)、Adobe Audition 多轨工程 (`.sesx`)、After Effects 脚本 (`AE.jsx`)、PR Bridge (`PR.jsx`/`PR_via_AE.jsx`)、通用 CMX 3600 EDL (`.edl`) |
| `mad/AE_export_ir.jsx` | 在 After Effects 内运行的逆向导出脚本（`File -> Scripts -> Run Script File...`），将 AE 合成中的视频/音频/标记导出回 `mad_project.json` |
| `mad/agent_cli.py` | 面向 AI Agent 的纯 JSON CLI（`inspect` / `clips` / `shots` / `edit` / `align-audio` / `measure-audio` / `export` / `import-nle`） |
| `qt_ui/mad_editor.py` | **默认主 UI**：精简 PySide6-Essentials 轻量化多轨剪辑器 `QtMadEditorWidget`（抗锯齿圆角 QPainter 时间轴 + 毛玻璃二级弹出菜单 `FrostedMenu` + Toast 提醒 + 异步抽帧 + Agent 1.2s 热重载），嵌入 `UtatsumugiWindow` 步骤 6 并被 `mad/desktop.py` 独立托管 |
| `mad/editor_view.py` | 旧版 Tkinter 备用剪辑器组件（仅在传入 `--legacy-ui` 时启用） |
| `mad/workflow.py` | 原有自动分析与初剪流水线，已升级为同时写出 `timeline.json`、`mad_project.json` 及默认跨软件工程 |
| `mad/desktop.py` | 独立运行入口（由 `mad/launch.cmd` 调用），直接承载 `MadEditorView` 并支持拖入/传参打开 `.json`/`.xml`/`.fcpxml`/`.sesx` |

---

## 2. 统一中间工程格式：`utatsumugi.timeline.v1` (`mad_project.json`)

### 2.1 时间基准与核心结构
- 默认帧率：`fps = {"num": 24000, "den": 1001}`（23.976 fps NDF）；音频采样率：`48000` Hz。
- 视频轨 `tracks.video[0].clips` 中每个片段都使用**稳定的字符串 ID**（如 `"c001"`, `"c002"`），方便 Agent 精确引用而不受数组下标位移影响：
  ```json
  {
    "id": "c003",
    "shot": "1-30",
    "source": 0,
    "media_id": "v1",
    "start": 99,
    "length": 54,
    "frame": 2805,
    "effect": "push",
    "effect_params": {},
    "transition_in": 0,
    "transition_out": 0,
    "scale": 100.0,
    "opacity": 1.0,
    "speed": 1.0,
    "lyric": "空門蒼(CV.高森奈津美)",
    "note": "",
    "locked": false
  }
  ```
  - `start`：在时间轴上的起始帧（整数帧）
  - `length`：片段持续帧数（≥1）
  - `frame`：源视频中的入点帧（`source_in`）
  - `effect`：`cut` | `push` | `dissolve` | `fade_in` | `fade_out` | `flash`
- 音频轨 `tracks.audio` 支持多轨（如 `A1` 原唱、`A2` 伴奏、`A3` 人声/音效）：
  ```json
  {
    "id": "A2",
    "name": "instrumental",
    "role": "aux",
    "path": "D:/.../instrumental.wav",
    "offset_sec": 0.425,
    "source_in_sec": 0.0,
    "duration_sec": 235.2,
    "gain_db": -1.35,
    "mute": false,
    "solo": false,
    "lufs": -12.65,
    "true_peak_dbtp": -0.4,
    "sync_confidence": 0.94
  }
  ```
- **与旧版 `timeline.json` 兼容**：`TimelineSession.load()` 自动识别旧版 `timeline.json` 并无损升级；保存时可同步写出 `timeline.json`（`also_write_legacy=True`）。

---

## 3. 波形对齐 / 响度匹配 与 Adobe Audition (AU) 的联动机制

本设计直接将**音频波形预处理**与 **Adobe Audition (`.sesx`)** 打通：

1. **偏移符号约定（务必保持一致）**：
   - `offset_sec > 0`：表示目标音轨应放在时间轴 `+offset_sec` 处（目标音轨前奏更短，比参考轨晚开始）。
   - `offset_sec < 0`：表示目标音轨前奏更长，需裁剪前导 `abs(offset_sec)`（导出到 XML / FCPXML / SESX 时会自动转为 `startPoint=0, sourceInPoint=abs(offset_sec)*sample_rate`）。
2. **混合对齐算法 (`mad/audio_tools.py:align_audio_offset`)**：
   - 先做 8000 Hz 归一化 PCM FFT 互相关；若置信度 `< 0.28`（例如纯人声对伴奏、或母带差异较大），自动切换 400 Hz 能量/起始点包络互相关（2.5ms 精度），取高置信度结果。
3. **EBU R128 响度匹配 (`measure_loudness` + `compute_loudness_match`)**：
   - 调用内置 FFmpeg `-af ebur128=peak=true` 获取积分响度（LUFS）与真峰值（dBTP），默认受 `-1.0 dBTP` 上限保护，仅应用固定线性增益（不压缩动态）。
4. **Audition `.sesx` 双向同步**：
   - `export_audition_sesx()` 将所有音轨的 `offset_sec`、`source_in_sec`、`gain_db`（转线性 `Audition.Fader` 参数）、`mute`/`solo`、参考视频轨及所有歌词/节拍 `markers`（按 48000 Hz 采样点写入 `<cues>`）导出为标准 `.sesx` v1.9。
   - `import_audition_sesx(sesx_path, base_project=existing_ir)` 可在用户在 AU 中微调音轨对齐/音量/标记后，无损合并回当前 MAD 工程（保留原视频轨片段不丢失！）。
5. **Windows `winsound` 重要踩坑备忘**：
   - Python 在 Windows 上调用 `winsound.PlaySound(bytes, SND_MEMORY | SND_ASYNC)` 会抛出 `RuntimeError: Cannot play asynchronously from memory`。
   - 因此 `AudioPlaybackController` 采用 2 个乒乓临时 WAV 文件 + `SND_FILENAME | SND_ASYNC`，退出时调用 `cleanup()` 清理，请勿改回 `SND_MEMORY`。

---

## 4. 跨软件 NLE 工程互通矩阵

| 目标软件 | 导出格式 | 导入回读 | 关键元数据无损回传机制 |
| :--- | :--- | :--- | :--- |
| **Premiere Pro (PR)** | FCP 7 XML (`.xml`, 推荐免 AE 直导) + `PR.jsx` / `PR_via_AE.jsx` | `import_fcp7_xml()` | `<mastercomment1>` 写入 `KM_SHOT=...\|KM_EFFECT=...\|KM_LYRIC=...`；音频增益写入 `Audio Levels` filter；序列 `<marker>` 完整保留 |
| **DaVinci Resolve (达芬奇)** | FCPXML 1.10 (`.fcpxml`) + FCP7 XML + CMX 3600 EDL | `import_fcpxml()` / `import_fcp7_xml()` | `<note>` 写入 `KM_SHOT/KM_EFFECT/KM_LYRIC`；音频以负轨 `lane="-1/-2"` + `<adjust-volume amount="XdB"/>` 挂接；`<marker>` 精确落帧 |
| **Adobe After Effects (AE)** | `AE.jsx`（内嵌完整 `utatsumugi.timeline.v1` IR） | 在 AE 内运行 `mad/AE_export_ir.jsx` 导出 JSON | 支持多音轨 `startTime` 与 `audioLevels` (dB)、`push`/`dissolve`/`fade_in`/`fade_out`、`CUT` + `MASTER 60fps` 双合成与歌词 Marker |
| **Adobe Audition (AU)** | 原生多轨工程 `.sesx` (v1.9) | `import_audition_sesx()` | `<clipNote>` 保留 `KM_TRACK_ID`/`KM_LUFS`/`KM_PEAK`；所有歌词/剪点作为 `<cues>` 采样点标记导入导出 |

---

## 5. AI Agent 编辑协议 (`mad/agent_cli.py` + 热重载)

AI Agent（GPT / Codex / Antigravity / DeepSeek Harness）应优先使用 CLI 修改工程，而不要手拼复杂 JSON，修改保存后轻剪辑器界面会在 1.2 秒内自动热重载（若界面无未保存冲突）或高亮提示刷新：

### 5.1 常用 CLI 命令
```powershell
# 1. 查看工程摘要与校验问题
.\runtime\python.exe -X utf8 mad\agent_cli.py inspect <mad_project.json> --with-shots

# 2. 查看视频片段列表与镜头库
.\runtime\python.exe -X utf8 mad\agent_cli.py clips <mad_project.json> --offset 0 --limit 50
.\runtime\python.exe -X utf8 mad\agent_cli.py shots <mad_project.json> --min-frames 48

# 3. 执行批量原子剪辑操作（可先加 --dry-run 试跑，--sync-legacy 同步旧版 timeline.json）
.\runtime\python.exe -X utf8 mad\agent_cli.py edit <mad_project.json> --ops "[{\"op\":\"replace_shot\",\"clip_id\":\"c003\",\"shot\":\"2-12\"},{\"op\":\"set_clip_props\",\"clip_id\":\"c003\",\"effect\":\"push\"}]" --sync-legacy

# 4. 波形对齐与 LUFS 响度匹配
.\runtime\python.exe -X utf8 mad\agent_cli.py align-audio <mad_project.json> --ref A1 --target A2 --match-lufs

# 5. 批量导出全部跨软件工程
.\runtime\python.exe -X utf8 mad\agent_cli.py export <mad_project.json> --targets pr_xml,fcpxml,au_sesx,ae_jsx,pr_jsx,edl

# 6. 从外部剪辑软件导入回 IR（AU 导入可加 --merge-into 合并至现有视频剪辑工程）
.\runtime\python.exe -X utf8 mad\agent_cli.py import-nle edit.fcpxml --output mad_project.json
.\runtime\python.exe -X utf8 mad\agent_cli.py import-nle mix.sesx --merge-into mad_project.json --output mad_project.json
```

### 5.2 支持的 17 种原子操作 (`TimelineSession.apply_op`)
- **视频剪辑**：`split_clip`、`trim_clip`（支持 `ripple: true/false`）、`slip_clip`、`replace_shot`、`delete_clip`（支持 `extend_neighbor: true` 保持全曲总时长）、`insert_clip`、`move_clip`、`swap_clips`、`set_clip_props`
- **标记轨**：`add_marker`、`update_marker`、`delete_marker`
- **音轨与波形**：`add_audio_track`、`update_audio_track`、`delete_audio_track`、`align_audio`、`match_loudness`

> 所有操作均受 `TimelineSession` 事务回滚保护：任意一步校验失败会自动回滚该次操作快照，不污染工程。

---

## 6. 给后续 GPT 的优先迭代建议（保持简洁，遵循 `docs/UI_DESIGN_STANDARD.md`！）

以下扩展点按高价值排序，建议每次改动严格遵守「轻量化 UI、不堆叠按钮」原则：
1. **卡拉 OK 歌词轨直通 MAD / AE**：在 `mad_project.json` 增加可选字幕轨（指向步骤 4 的逐字 `.lrc` 或步骤 5 的 `.ass`），在 `AE.jsx` 中自动生成对应的 AE 文字层/逐字扫色表达式，形成「卡拉 OK + MAD」最强差异化闭环。
2. **节拍网格吸附（Beat Snap）**：基于 `project["bpm"]` 与相位在 `TimelineCanvas` 背景绘制淡淡的节拍竖线，切割/修剪时支持按住 `Alt` 吸附到最近鼓点或歌词 Marker。
3. **V2 叠加轨 / 简单文字或转场预演**：目前核心为单主视频轨 `V1`；`tracks.video` 数组已为多轨结构，扩展 V2（如空镜叠加、黑场淡入淡出实时预览）无需修改 Schema。
4. **更流畅的实时视频预览**：当前 `_FrameDecoder` 采用单帧 FFmpeg 抽帧 + LRU 缓存 + 拼版缩略图瞬时回退；后续可在播放状态下按片段起止段用 FFmpeg 管道连续读帧流（640×360 RGB24 pipe），实现真 24fps 丝滑播放。
5. **OpenTimelineIO (`.otio`) 兼容层**：`utatsumugi.timeline.v1` 结构与 OTIO 概念高度一致，如需对接更多影视工具可极低成本在 `mad/interchange.py` 新增 `export_otio` / `import_otio`。
6. **Agent 语义剪辑 Skill / 预设指令**：结合镜头库的 `motion` 分值与音频 `flux` 能量曲线，封装高阶 Agent 宏命令（如「副歌段全部换高动感镜头 + 每 4 拍加 push」）。

---

## 7. 回归验证

```powershell
.\runtime\python.exe -X utf8 -m unittest test_workflow_and_mad.py -v
```
