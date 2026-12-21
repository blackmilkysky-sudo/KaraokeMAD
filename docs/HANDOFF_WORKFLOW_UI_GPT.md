# 歌紡ぎ（Utatsumugi）工作流 UI 框架 · GPT 交接文档

> **品牌与 UI 技术栈升级说明**：
> - 本项目已正式命名为 **`歌紡ぎ / うたつむぎ（Utatsumugi）`**（原 `KaraokeMAD`），新建工程清单默认 `utatsumugi.project.json`（兼容旧版 `karaokemad.project.json` 与 `%LOCALAPPDATA%\KaraokeMAD\settings.json`）。
> - 主界面已重构为精简 **PySide6-Essentials（Qt 6.12，独立于 `ui_vendor/`）清透浅色毛玻璃 UI**（支持 Win11 原生 Mica/圆角与一键暗色毛玻璃），原有 Tkinter 界面保留在 `studio_shell.py` / `--legacy-ui` 备用。
> - **开始任何 UI 开发前，请务必先阅读《[UI_DESIGN_STANDARD.md](./UI_DESIGN_STANDARD.md)》**，严格遵守扁平圆角、**极简文案 + `!` 悬浮提示 (`InfoHint`)**、次要功能默认折叠 (`CollapsibleGlassCard`)、禁止方形原生复选框、禁止路径文字截断成省略号、动效规范、Toast 报错提醒与毛玻璃二级菜单标准。

---

## 1. 核心架构与文件清单

| 文件路径 | 职责 | 状态 |
| :--- | :--- | :--- |
| `docs/UI_DESIGN_STANDARD.md` | **UI 设计规范标准 v1.1**（浅/深毛玻璃 Token、圆角、**`!` 悬浮提示与极简文案原则**、次要折叠、防省略号规则、动效参数与标准组件） | 已完成 |
| `qt_ui/theme.py` | `ThemeTokens`（Light/Dark 毛玻璃）、全局 QSS、`qcolor()` 解析助手与 Windows 11 DWM Mica/标题栏钩子 | 已完成 |
| `qt_ui/widgets.py` | 标准组件库：`FramelessTitleBar`、`InfoHint`（`!` 悬浮说明）、`GlassCard`、`CollapsibleGlassCard`（次要模块默认折叠）、`ToggleSwitch`、`PillButton`、`PathField`、`FrostedMenu`、`ToastManager`、`AnimatedStack`、`SlotPlaceholder` | 已完成 |
| `qt_ui/shell.py` | 无边框主壳体 `UtatsumugiWindow`：一体透明顶栏 + 8 向边缘缩放 + 左侧 226px 通透导航栏 + 7 步动效切换 + 全局拖拽分流 + Toast 报错栈与 `register_step` / `register_slot_widget` API | 已完成 |
| `qt_ui/pages.py` | 7 个极简步骤页面（步骤 2 **Off Vocal / Inst 分离置顶** + 独立和声/波形对齐默认折叠与 `进阶功能 ▾` 菜单；LRCLIB 搜词 + 双注音同屏歌词页；原创「音节织带」逐字打轴页；5 个单行 `SlotPlaceholder`） | 已完成 |
| `qt_ui/lyrics_extras.py` | 双注音同屏三层预览组件 `DualRubyPreviewWidget` 与开源合规 `LyricsSearchDialog`（LRCLIB） | 已完成 |
| `qt_ui/timing_editor.py` | 原创「音节织带」软件内手动调轴工作台 `SyllableRibbonWorkbench`（详见 `docs/HANDOFF_TIMING_AND_LYRICS_GPT.md`） | 已完成 |
| `auto_timing.py` / `timing_bridge.py` / `dual_ruby.py` / `lyrics_search.py` | 离线 CTC 自动逐字初稿引擎、**SUG / Lin-K / RL 外部打轴桥接与 Agent CLI**、双注音解析/ASS导出引擎、LRCLIB 检索客户端与 CLI（详见 `docs/HANDOFF_TIMING_AND_LYRICS_GPT.md`） | 已完成 |
| `qt_ui/mad_editor.py` | PySide6 轻量化 MAD 剪辑器（详见 `docs/HANDOFF_MAD_NLE_GPT.md`） | 已完成 |
| `backing_vocals.py` | **方案 A 独立和声（Backing Vocals）二段 ONNX 提取引擎与 CLI**（`UVR_MDXNET_KARA_2.onnx` + 可选去混响 `Reverb_HQ_By_FoxJoy.onnx` + 括号段门控 + 官方 Off Vocal 对齐 + AU `.sesx` 三轨导出） | 已完成 |
| `proofing.py` | 多源人名联网核对：日语维基百科（快速失败记忆）→ **Bangumi 番组计划 (`api.bgm.tv`)** → **萌娘百科** → **百度百科 (`wapbaike.baidu.com`)** | 已完成 |
| `workflow_state.py` | 共享工程上下文 `ProjectContext`（`utatsumugi.project.json`，兼容旧版 `karaokemad.project.json`）、同步事件总线与环境检测 | 已完成 |
| `app.py` | 默认启动入口（由 `启动歌紡ぎ.cmd` / `启动歌词助手.cmd` 调用）。默认启动 PySide6 新界面；`--legacy-ui` 回退 Tkinter 壳体，`--legacy-lyrics` 回退旧歌词窗口 | 已完成 |

---

## 2. 共享状态协议：`ProjectContext` (`workflow_state.py`)

所有步骤面板都通过构造函数 `panel(parent, context, shell)` 拿到同一个 `ProjectContext` 实例。

### 2.1 工程文件格式 (`utatsumugi.project.json`)
- Schema 版本：`utatsumugi.project.v1`（向下兼容读取 `karaokemad.project.v1` 与 `karaokemad.project.json`）
- 原子写入（临时文件 + `replace`），避免中断损坏。
- 核心字段（可通过 `ctx.update(field=value)` 更新并自动保存与广播事件）：
  - `song_title: str`
  - `source_audio: str`（原唱）
  - `instrumental_audio: str`（纯伴奏）
  - `vocals_audio: str`（分离人声）
  - `chorus_audio: str`（**预留**：去主唱留和声伴奏）
  - `audio_sync: dict`（波形对齐偏移、置信度、LUFS 与真峰值、匹配增益）
  - `lyrics_file: str`（歌词编辑稿）
  - `reference_json: str`（同字异读参考快照）
  - `timed_lrc: str`（逐字打轴后的 LRC）
  - `nicokara_project: str`（关联的 `.n3proj`）
  - `cue_font_file: str`（自定义 `●` 提示点 `.ttf`）
  - `mad_videos: list[str]`（MAD 视频素材列表）
  - `mad_work_dir: str`（MAD 工作目录）
  - `mad_project_file: str`（统一 `mad_project.json` 或 `timeline.json`）
  - `export_dir: str`、`exports: dict[str, str]`（各导出文件路径映射）
  - `extras: dict[str, dict]`（**推荐 GPT 使用的命名空间扩展存储**）

### 2.2 给 GPT 的状态读写规范
1. **不要直接改写 `ProjectContext.FIELDS` 外的实例属性并期望落盘**。新增模块私有状态请统一走：
   ```python
   ctx.set_extra("timing_ctc", {"model": "kaiwa-kana-ctc", "confidence_threshold": 0.75})
   cfg = ctx.get_extra("timing_ctc", {})
   ```
2. **跨步骤联动请订阅事件总线**，不要跨面板直接耦合内部控件：
   ```python
   ctx.subscribe("field.vocals_audio", lambda _p: QtCore.QTimer.singleShot(0, self.refresh))
   ctx.subscribe("context.changed", lambda _diff: QtCore.QTimer.singleShot(0, self.refresh))
   ```
   > 注意：后台线程更新 UI 必须使用 Qt `Signal` 或 `QtCore.QTimer.singleShot(0, ...)` 切回主线程。
3. **读取外部工具路径**：禁止硬编码 `D:\...`，一律调用 `ctx.tool_path(key)`，支持键：`strange_uta_game`（SUG）、`link_lyrics`（Lin-K Lyrics）、`rhythmica_lyrics`、`nicokara`、`after_effects`、`premiere`、`davinci`、`audition`；用户手动选择后调用 `ctx.set_tool_path(key, chosen_path)` 即可自动持久化到 `%LOCALAPPDATA%\Utatsumugi\settings.json`（首次读取时自动兼容旧版 `KaraokeMAD\settings.json`）。

---

## 3. 步骤与插槽扩展协议（GPT 填内容指南）

### 3.1 方式 A：向预留 `SlotPlaceholder` 挂载 PySide6 组件（最推荐，零侵入）

壳体已内置 5 个命名的 `SlotPlaceholder`，GPT 只需按照《[UI_DESIGN_STANDARD.md](./UI_DESIGN_STANDARD.md)》编写组件并调用 `shell.register_slot_widget(slot_id, factory)` 即可无缝替换占位卡片：

```python
from qt_ui.widgets import GlassCard, PillButton, ToggleSwitch

def build_ctc_align_widget(parent, ctx, shell):
    card = GlassCard("AI 自动逐字对齐 (kaiwa-kana-ctc)", "复用本地 ONNX 模型生成逐字 LRC 初稿", parent=parent)
    sw = ToggleSwitch(True, "优先使用已分离人声 (vocals.wav)")
    card.body.addWidget(sw)
    btn = PillButton("生成初稿", variant="primary")
    btn.clicked.connect(lambda: shell.toast("已开始对齐", "完成后将写入 ctx.timed_lrc", tone="info"))
    card.body.addWidget(btn)
    return card

shell.register_slot_widget("timing.auto_align", build_ctc_align_widget)
```

### 3.2 已预留的 5 个插槽总表

2026-12-13 更新。表格记录原始分工。第 5、7 步的逐字 ASS、双注音、背景预览、N3 换源和多版本封装现已内置。原插槽 ID 继续接受额外组件，未挂载时隐藏。后续开发以 [ROADMAP.md](ROADMAP.md) 为准。

| `slot_id` | 所在步骤 | 规划填入功能 | 建议读写的 `ProjectContext` 键 |
| :--- | :--- | :--- | :--- |
| `project.extensions` | ① 工程与环境 | 工程模板、多曲批处理队列、自定义预设管理 | `project_dir`, `song_title`, `extras["project"]` |
| `audio.advanced_separation` | ② 伴奏分离 | RoFormer GPU 加速模型、ONNX DirectML/CUDA 加速开关、多段音频静音裁剪与拼接（注：Off Vocal 分离、方案 A 独立和声与波形对齐已内置于本页） | `source_audio`, `vocals_audio`, `chorus_audio`, `audio_sync`, `extras["audio"]` |
| `timing.auto_align` | ④ 逐字打轴 | 多语种（中/英/韩 Whisper / Wav2Vec2）对齐引擎扩展（注：日语本地 CTC 自动初稿与「音节织带」工作台已内置于本页） | `vocals_audio`, `source_audio`, `lyrics_file`, `timed_lrc`, `reference_json` |
| `nicokara.studio_bridge` | ⑤ 字幕与 NicoKara | 从零生成 `.n3proj`、导出标准卡拉 OK `.ass`、双注音/多角色分色、**生成 AE 字幕图层脚本直通阶段 6** | `nicokara_project`, `timed_lrc`, `cue_font_file`, `extras["nicokara"]` |
| `export.mux_and_package` | ⑦ 导出与交付 | On Vocal / Off Vocal / 和声版 FFmpeg 批量无损混流（FLAC/AAC）、音画时长差检查、打包质检 | `export_dir`, `exports`, `source_audio`, `instrumental_audio`, `chorus_audio` |

### 3.3 方式 B：新增或整体替换一个步骤 (`shell.register_step`)
如需新增独立步骤或重写某个步骤页面，继承 `qt_ui.pages.BasePage` 并实现生命周期方法：
- `on_enter(payload=None)`：每次切换到本步骤时触发
- `on_leave() -> bool`：切出前触发（例如暂停音频播放；返回 `False` 可阻止离开）
- `refresh()`：根据 `self.ctx` 同步界面
- `can_close() -> bool`：关闭整个应用前未保存拦截
- `cleanup()`：退出时释放后台线程、定时器和音频设备

然后调用 `shell.register_step(QtStepSpec(...), index=...)` 即可自动刷新左侧导航栏。

### 3.4 步骤 2 优先级布局：Off Vocal 优先 + 独立和声与波形对齐默认折叠
步骤 2（`qt_ui/pages.py:AudioPage`，导航标签 `② 伴奏分离`）严格遵循制作优先级：
1. **首屏唯一展开主卡片：伴奏与人声分离（Off Vocal / Inst）**：直接调用 `separate.separate()`（`UVR-MDX-NET-Inst_HQ_3.onnx`）输出 `instrumental.wav` + `vocals.wav`，或打开「直接导入官方 Inst.」开关调用 `separate.import_instrumental()` 无损转码导入；附 `进阶功能 ▾` 毛玻璃二级菜单一键切换下方次要面板与模型安装。
2. **默认折叠卡片 `c_bv`：独立和声提取（Backing Vocals · 方案 A，`backing_vocals.py`）**：默认 `expanded=False`，按需展开后可复用上方 `vocals.wav` 运行 `UVR_MDXNET_KARA_2.onnx` 提取 `backing_vocals.wav` 并合成一人卡拉OK伴奏 `chorus_instrumental.wav`；内置全部 4 项开关（官方无损底轨对齐替换、`Reverb_HQ_By_FoxJoy.onnx` 去混响、LRC 括号段平滑门控、同步导出三轨 AU `.sesx`）。
3. **默认折叠卡片 `c_al`：波形对齐与响度匹配**：默认 `expanded=False`，按需展开做毫秒级波形互相关偏移校正、EBU R128 LUFS 匹配（`-1.0 dBTP` 防削波）与 AU `.sesx` 导出。
- 后续 GPT 若需在 `audio.advanced_separation` 槽位追加 RoFormer GPU 模型或静音拼接，请同样保持**不抢占 Off Vocal 首屏视觉焦点**。

---

## 4. UI 视觉、DPI 与便携运行时约束（必读）

1. **禁止引入未打包的第三方库**：程序通过 `.\runtime\python.exe`（Python 3.13.14）运行，可用包仅限标准库 + `ui_vendor/`（**仅限精简 `PySide6-Essentials` + `shiboken6`**，严禁安装 `PySide6-Addons`/`QtWebEngine`）+ `vendor/` + `audio_vendor/`。
2. **统一视觉主题、极简文案与防省略号原则**：必须严格遵循《[UI_DESIGN_STANDARD.md](./UI_DESIGN_STANDARD.md)》v1.1，使用 `qt_ui/widgets.py` 的 `InfoHint`（`!` 悬浮说明）、`GlassCard`、`CollapsibleGlassCard`、`ToggleSwitch`、`PathField`、`FrostedMenu`、`ToastManager`；**严禁在页面堆砌大段常驻说明文字**，一律收进 `!` 悬浮提示。
3. **Windows 进程规范**：所有 `subprocess` 调用外部命令/FFmpeg 必须传入 `creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)`，防止黑框闪烁。
4. **全局拖拽路由**：`qt_ui/shell.py` 的 `import_paths()` 已统一按后缀分流文件（`.lrc/.srt/.ass` → 步骤 3，`.sug` → 步骤 4 自动回读，音频 → 步骤 2，视频 → 步骤 6，`.n3proj` → 步骤 5+上下文，`.json/.xml/.fcpxml/.sesx` → 步骤 6）。不要在子页面重复抢占顶层拖拽事件。
5. **CLI 保持向下兼容**：现有 `lyrics.py`、`proof_cli.py`、`separate.py`、`cue.py` 与新增的 `mad/agent_cli.py` 均面向外部 AI Agent，修改任何内部逻辑时须保证省略 `--output` 时的 stdout JSON 契约不变。

---

## 5. 回归验证命令

后续 GPT 每次填入功能后，请务必用便携运行时跑完以下测试：

```powershell
.\runtime\python.exe -X utf8 -m unittest test_proofing.py test_ruby_positions.py test_workflow_and_mad.py -v
```
