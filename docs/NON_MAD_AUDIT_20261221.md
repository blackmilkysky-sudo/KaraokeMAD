# 非 MAD 模块全面审计与优化清单（2026-12-21）

> **审计范围**：除 GPT/Codex 负责的 MAD 剪辑模块（`mad/*`、`qt_ui/mad_*.py`、`qt_ui/shot_review.py`、`qt_ui/reference_gallery.py`、`transition_qc.py`、`test_mad_*.py`、`test_adobe_*.py`）以外的全部代码、UI、启动器与工程链路。  
> **实施策略**：严格遵守当前 1.0 收口边界，按 **从简单到复杂** 顺序分批修复 `N1`–`N9`（低风险高收益、100% 向后兼容）；涉及大规模删改或架构重构的 `B1`–`B8` 归入 1.1 待办清单，待确认后再推进。

---

## 执行总览与进度追踪

| 编号 | 批次 | 模块 / 文件 | 问题摘要 | 风险/复杂度 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `N1` | Tier 1a | `qt_ui/pages.py` | 第 7 步合并 PR/AE 字幕把 `karaoke_video` 字典直接传给 `Path()` 报 `TypeError` | 低 | 已修复并验证 |
| `N2` | Tier 1a | `nle_launcher.py`, `qt_ui/pages.py`, `qt_ui/karaoke_studio.py` | 第 7 步打开本机 NLE 软件的导出键名失配（`premiere_xml` vs `pr_xml` 等） | 低 | 已修复并验证 |
| `N3` | Tier 1a | `qt_ui/karaoke_studio.py` | 第 5 步 NicoKara 预览在 `play_window` 解码前记录时钟锚点，导致音画偏移 | 低 | 已修复并验证 |
| `N4` | Tier 1a | `qt_ui/widgets.py` | `_ToastCard` 同时设置阴影与透明度 `QGraphicsEffect`，后者直接覆盖前者 | 低 | 已修复并验证 |
| `N5` | Tier 1b | `启动歌紡ぎ.cmd`, `启动歌词助手.cmd` | 启动脚本未清理宿主 `PYTHONPATH` / `QT_PLUGIN_PATH` 等环境变量（并统一 CRLF 字节一致） | 低 | 已修复并验证 |
| `N6` | Tier 1b | `workflow_state.py`, `app.py`, `song_runner.py` | 残留开发者本机硬编码路径（旧版第三方工具目录等）及 `D:\`/`E:\` 根目录扫描 | 低 | 已修复并验证 |
| `N7` | Tier 1b | `qt_ui/pages.py` | 4 个主页面 `ctx.subscribe` 匿名 lambda 未在 `cleanup()` 解绑；`_launch_helper_script` 死分支；2 处空 `SlotPlaceholder` 占位卡片 | 低 | 已修复并验证 |
| `N8` | Tier 2a | `ort_backend.py`, `separate.py`, `backing_vocals.py`, `singing.py`, `multilang_align.py`, `auto_timing.py`, `qt_ui/pages.py`, `qt_ui/timing_editor.py` | 耗时后台任务缺少取消通道与窗口关闭拦截（`can_close()`）；另顺带修复第 2 步 `import_instrumental` 单元素元组未解包导致路径畸形的隐性 Bug | 中 | 已修复并验证 |
| `N9` | Tier 2b | `workflow_state.py`, `nle_launcher.py`, `audio_drift.py`, `delivery_audit.py`, `subtitle_pixels.py` | Store 版 NicoKara 检测与 `_resolve_ffmpeg()` 多处重复实现，向后兼容地收口 | 中 | 已修复并验证 |
| `B1`–`B2`, `B7b` | Tier 3 | 1.1 剩余待办 | 清理旧 Tkinter 外壳、拆分超大文件与接入 RoFormer（需同步发布清单） | 高 | 1.1 待办 |
| `B3` | Tier 3 (1.1 先行) | `qt_ui/audio_player.py`, `qt_ui/timing_editor.py`, `qt_ui/karaoke_studio.py` | Windows 原生 `winmm.dll` 内存直播 PCM 引擎（零临时 WAV、自动回退 `winsound`）+ 第 4/5 步音量滑块与 0.5×/0.75×/1.0×/1.25× 倍速 | 中 | 已实现并验证 |
| `B4` | Tier 3 (1.1 先行) | `nico_renderer.py`, `qt_ui/karaoke_studio.py` | 第 5 步预览播放升级为单条受控 FFmpeg 连续帧流（`VideoPreviewStream`） | 中 | 已实现并验证 |
| `B5` | Tier 3 (1.1 先行) | `n3_model.py`, `ae_lyrics.py`, `qt_ui/karaoke_studio.py`, `qt_ui/workflow_tools.py` | `singer_roles` 导出为 `.n3proj` 多声部画刷预设与 `FontIndex`；`ae_lyrics.py` 同步 NicoKara 渐变/双描边/投影/间奏 `●` 提示点 | 中 | 已实现并验证 |
| `B6` | Tier 3 (1.1 先行) | `nico_renderer.py`, `delivery.py`, `qt_ui/karaoke_studio.py` | 可选 GPU 硬件 H.264 编码探测（NVENC / QSV / AMF）、第 7 步选择器与 `auto` 失败回退 `libx264` | 中 | 已实现并验证 |
| `B7a` | Tier 3 (1.1 先行) | `batch_projects.py`, `qt_ui/workflow_tools.py` | 批量建歌接入可暂停、可取消、可断点续跑的批量执行队列与 UI（支持伴奏分离/自动打轴/ASS/SRT/VTT） | 中 | 已实现并验证 |
| `B8` | Tier 3 (1.1 先行) | `qt_ui/theme.py` | 全项目 `QMessageBox` 统一接入暗/浅色液态玻璃样式与强调色默认按钮 | 低 | 已实现并验证 |
| `F4` | Tier 3 (1.1 新增) | `karaoke.py`, `workflow_state.py`, `qt_ui/workflow_tools.py` | 多格式字幕导出（SRT / WebVTT / B站·YouTube 简介时间戳）+ 单曲工程一键便携归档/安全解压重连 ZIP | 低 | 已实现并验证 |

---

## 一、Tier 1a：具体运行 Bug 与视觉缺陷（最简单、优先修复）

### N1. 第 7 步合并 PR/AE 字幕读取 `karaoke_video` 字典导致崩溃
- **位置**：`qt_ui/pages.py:2192-2196`
- **现象与根因**：`ExportPage._export_merged_nle()` 在未加载 MAD 工程时回退读取 `cand_v = self.ctx.exports.get("mad_video") or self.ctx.get_extra("karaoke_video") or ""`，随后直接调用 `Path(cand_v).is_file()`。但 `karaoke_video` 在 `qt_ui/shell.py:486` 与 `qt_ui/karaoke_studio.py:59-60` 中是以字典 `{"path": "...", "source": "..."}` 形式写入的，导致无 MAD 工程而有背景视频时触发 `TypeError: argument should be a str or an os.PathLike object where __fspath__ returns a str, not 'dict'`。
- **修复方案**：改用 `karaoke_studio.video_path(self.ctx)` 提取字符串路径（或对字典安全提取 `cand_v.get("path", "")`）。

### N2. 第 7 步打开本机 NLE 软件的导出键名失配
- **位置**：`qt_ui/pages.py:2306-2355`、`qt_ui/karaoke_studio.py:1962-1968`
- **现象与根因**：`interchange.export_targets()` 写回 `ctx.exports` 的键名是 `pr_xml`、`au_sesx`、`fcpxml`、`ae_jsx`、`edl`。但：
  1. `ExportPage._show_open_local_nle_menu()` 查找的是 `premiere_xml`、`audition_sesx`、`davinci_fcpxml`，导致找不到刚导出的工程，只能重复生成一份带版本号的新工程；
  2. `Delivery.finish()` 勾选「交付后用本机软件打开」时同样只查旧键名，错过已导出的 `pr_xml` / `pr_merged_xml` / `ae_merged_jsx` / `au_sesx` / `fcpxml`，直接回退成打开视频文件。
- **修复方案**：统一优先查找规范键名（Premiere 优先 `pr_merged_xml` → `pr_xml` → `premiere_xml`；AE 优先 `ae_merged_jsx` → `ae_jsx` → `ae_lyrics`；Audition 优先 `au_sesx` → `audition_sesx` → `audio_sync_sesx` → `backing_au_sesx`；DaVinci 优先 `fcpxml` → `davinci_fcpxml`），保持对历史工程 JSON 键名的完全兼容。

### N3. 第 5 步 NicoKara 实时预览音画时钟漂移
- **位置**：`qt_ui/karaoke_studio.py:1063-1146`
- **现象与根因**：`Studio.start_play()` 在调用 `self._audio_player.play_window(...)` **之前**就记录了 `self._play_anchor_wall = time.monotonic()`。而 `SliceAuditionPlayer.play_window()` 需同步解码或裁剪临时 WAV（首次播放或较长音频约耗时 100–400 ms），并在 `winsound.PlaySound` 成功之后才记录音频起播时间戳 `_wall_t0`。此外，`select_audio_track()` 热切音轨与 `_on_audio_toggle()` 重新开声也未同步重锚，导致字幕扫词快于实际声音。
- **修复方案**：在 `play_window()` 返回后再重置 `_play_anchor_wall` / `_play_anchor_t`；且 `_on_play_tick()` 在音频开启且 `self._audio_player.is_playing` 时优先读取 `self._audio_player.current_time()` 作为主时钟，彻底消除起播与切轨的音画偏移。

### N4. Toast 通知卡片阴影效果被淡入淡出特效覆盖
- **位置**：`qt_ui/widgets.py:701, 750-751`
- **现象与根因**：`_ToastCard.__init__()` 先调用 `_apply_soft_shadow(self, ...)` 挂载 `QGraphicsDropShadowEffect`，50 行后又调用 `self.setGraphicsEffect(self._op)` 挂载 `QGraphicsOpacityEffect`。Qt 中每个 `QWidget` 同时只能持有一个 `QGraphicsEffect`，因此投影被立即销毁且无效。
- **修复方案**：将 `_ToastCard` 拆成透明外层容器（负责整体淡入淡出的 `QGraphicsOpacityEffect` 与阴影边距）和内层 `#ToastCard` 圆角面板（负责样式与 `QGraphicsDropShadowEffect`），让柔和投影与淡入淡出动画同时生效，同时保持 `ToastManager` 布局与关闭信号接口完全不变。

---

## 二、Tier 1b：启动器隔离、个人路径清理与生命周期/死代码治理

### N5. 便携版启动脚本 `.cmd` 缺少环境隔离
- **位置**：`启动歌紡ぎ.cmd`、`启动歌词助手.cmd`
- **现象与根因**：当前仅调用 `%~dp0runtime\pythonw.exe -X utf8`，未清理宿主系统中可能存在的 `PYTHONPATH`、`PYTHONHOME`、`PYTHONSTARTUP`、`PYTHONUSERBASE`、`VIRTUAL_ENV`、`CONDA_PREFIX`、`QT_PLUGIN_PATH`、`QT_QPA_PLATFORM_PLUGIN_PATH`、`IMAGEIO_FFMPEG_EXE` 等变量，也未设置 `PYTHONNOUSERSITE=1`。在装有 Anaconda / 其他 Qt 软件的用户机器上容易触发 DLL 冲突或加载错位插件。
- **修复方案**：在两个 `.cmd` 中以**字节完全一致**的方式（满足 `test_release_readiness.py` 断言）在 `setlocal` 后清空上述变量并设置 `set "PYTHONNOUSERSITE=1"`，保留 `runtime\python.exe" -X utf8` 与 `exit /b 1`。

### N6. 清理开发者本机硬编码路径与宽泛根目录扫描
- **位置**：
  - `workflow_state.py:260-352, 396-404`（含旧开发机硬编码的 Adobe / 打轴工具绝对路径，且 `_scan_adobe_family` 直接扫描整个 `D:\`、`E:\` 根目录）
  - `app.py:18, 928`（残留旧开发机硬编码的 `RL` 绝对路径）
  - `song_runner.py:574-582`（建议命令占位符出现具体盘符示例路径）
- **修复方案**：
  - `workflow_state.py`：`TOOL_SPECS` 仅保留标准 `Program Files` / `Program Files (x86)` / 常见便携目录（基于环境变量动态拼接，去掉开发机个人目录），`_scan_adobe_family` 改为仅扫描 `ProgramFiles` / `ProgramFiles(x86)` 与常见盘符下的 `Program Files\Adobe` / `Adobe` 目录，不再遍历 `D:\` / `E:\` 根目录下所有无关目录；仍通过 `PATH`、Windows `App Paths` 注册表及用户手动覆盖（`settings.json`）精准定位非默认盘符安装路径。
  - `app.py`：移除硬编码 `RL` 个人路径，优先走 `workflow_state.detect_tool_path` / `context.tool_path('rhythmica_lyrics')`，找不到时友好提示用户指定路径。
  - `song_runner.py`：建议命令示例改用通用占位路径（如 `<歌词.lrc>`、`<人声.wav>`、`<素材目录>` 或相对示例路径）。

### N7. 清理未解绑的事件订阅、死辅助分支与冗余占位卡片
- **位置**：`qt_ui/pages.py:135-156, 271-284, 657-675, 2035, 2170`
- **现象与根因**：
  1. `ProjectPage`、`AudioPage`、`NicoKaraPage`、`ExportPage` 均使用 `self.ctx.subscribe("context.changed", lambda _p: QtCore.QTimer.singleShot(0, self.refresh))`，且未在 `cleanup()` 中解绑。在多实例测试或窗口重建时，已销毁页面仍残留在 `ctx` 回调列表里；
  2. `_launch_helper_script()` 中的 `"styles"` 与 `"cue"` 分支全仓库零调用（死代码）；
  3. `project.extensions` 与 `audio.advanced_separation` 仍使用始终可见的 `SlotPlaceholder`（「预留」说明卡片），而其它页面（第 4/5/7 步）已升级为无插件时自动隐藏的 `_OptionalExtension`。
- **修复方案**：
  1. 为这 4 个页面抽取具名回调 `_on_context_changed` 并在 `cleanup()` 中显式调用 `self.ctx.unsubscribe("context.changed", ...)`；
  2. 删除 `_launch_helper_script` 死分支 `"styles"` 与 `"cue"`，保留 `"legacy_lyrics"`；
  3. 将 `project.extensions` 与 `audio.advanced_separation` 改为 `_OptionalExtension`（槽位 ID 与 `register_slot_widget` 契约完全不变，默认界面更干净）。

---

## 三、Tier 2a：后台耗时任务可取消与窗口关闭保护

### N8. 为分离、和声、自动打轴与透明字幕轨合并补齐取消与 `can_close()` 保护
- **涉及模块**：
  - 后端：`separate.py`、`backing_vocals.py`、`auto_timing.py`（及内部对齐循环 `multilang_align.py` / `singing.py`）、`nle_merge.py`
  - 前端：`qt_ui/pages.py`（`AudioPage`、`TimingPage`、`ExportPage`）、`qt_ui/timing_editor.py`
- **现象与根因**：
  - 目前仅第 7 步 `Delivery` 与音频波形渲染支持 `threading.Event` 取消与 `can_close()` 提示；
  - 音频分离（数分钟）、和声提取（多次 MDX 推理）、自动打轴（ONNX CTC / 多语种对齐）、第 7 步透明字幕轨 `.mov` 渲染均为不可中断的后台线程，且 `AudioPage`、`TimingPage` 未覆盖 `can_close()`，`ExportPage.can_close()` 也未检查透明轨合并任务。用户关闭窗口时可能直接杀进程或留下半成品文件。
- **修复方案**（100% 向后兼容，新增参数均默认 `None`）：
  1. `separate.py`：在 `_decode`、`_infer`、`run_mdx_array`、`separate`、`import_instrumental` 支持 `cancelled: Callable[[], bool] | None = None`；`_decode` 用 `Popen` 轮询并在取消时终止 FFmpeg 子进程，`_infer` 按 chunk 轮询并在取消时抛出 `InterruptedError("已取消音频分离")`；
  2. `backing_vocals.py`：在 `extract_backing_vocals` 支持 `cancelled=None`，透传至 `sep._decode` 与 `sep.run_mdx_array`，并在各阶段前检查取消；
  3. `auto_timing.py` / `multilang_align.py` / `singing.py`：在 `auto_align_ctc`、`auto_align` 及切分/推理循环支持 `cancelled=None`，取消时抛出 `InterruptedError("已取消自动打轴")`；
  4. `nle_merge.py`：在 `export_merged_pr_bundle` 支持 `cancelled=None` 与 `progress=None`，透传至 `nico_renderer.render_alpha_overlay_mov`；
  5. UI 层：`AudioPage` 为人声分离与和声提取添加取消按钮与 `can_close()` 检查；`TimingPage` / `SyllableRibbonWorkbench` 为 AI 自动打轴添加取消按钮与 `can_close()` 检查；`ExportPage` 为透明字幕轨合并添加取消按钮与 `can_close()` 检查；捕获 `InterruptedError` 时提示黄色警告 Toast 而非报错。

---

## 四、Tier 2b：非破坏性公共逻辑收口

### N9. 收口重复的 Store 版 NicoKara 检测与 FFmpeg 路径解析
- **涉及模块**：`workflow_state.py`、`nle_launcher.py`、`audio_drift.py`、`delivery_audit.py`、`subtitle_pixels.py`、`karaoke.py`
- **现象与根因**：
  1. Microsoft Store 版 `NicoKaraMaker3` 注册表查找逻辑在 `workflow_state.py:434` 与 `nle_launcher.py:129` 各写了一份（`portable_check.py:717` 需保持只读独立自包含，故不强耦合）；
  2. FFmpeg 解析逻辑 `_resolve_ffmpeg()` 在 `audio_drift.py`、`delivery_audit.py`、`subtitle_pixels.py`、`karaoke.py` 与 `workflow_state._detect_ffmpeg()` 中重复实现，个别文件缺少异常兜底或对 `workflow_state.detect_environment` 逻辑有细微偏差。
- **修复方案**：
  - 在 `workflow_state.py` 提供公开复用函数 `find_store_nicokara()` 与 `resolve_ffmpeg()`（保留 `_store_nicokara` / `_detect_ffmpeg` 兼容别名）；
  - 让 `nle_launcher.py` 直接调用 `workflow_state.find_store_nicokara()`；
  - 让 `audio_drift.py`、`delivery_audit.py`、`subtitle_pixels.py`、`karaoke.py` 的 `_resolve_ffmpeg()` 改为委托 `workflow_state.resolve_ffmpeg()`（保留各模块原有函数名，不破坏现有单测对模块级 `_resolve_ffmpeg` 的 monkeypatch）。

---

## 五、Tier 3：1.1 架构减负与功能演进（已完成 B3 / B4 / B5 / B6 / B7a / B8 / F4）

> 不影响 1.0 冻结契约与 GPT 未完工作的 7 项 1.1 内容均已落地并验证；仅剩涉及发布清单/文件结构大改的 `B1`、`B2`、`B7b` 留待 1.0 发版后推进：

| 编号 | 类别 | 状态 | 说明 |
| --- | --- | --- | --- |
| `B1` | 架构清理 | 1.1 待办 | 清理或移出约 4,780 行旧版 Tkinter 外壳（`app.py` 编辑器、`studio_shell.py`、`workflow_steps.py`、`ui_theme.py`、`audio_dialog.py`、`reading_dialog.py`、`proof_dialog.py`、`styles.py`、`cue.py`、`vendor/tkinterdnd2`），同步更新 `tools/build_release.py` 与 `portable_check.py`。 |
| `B2` | 可维护性 | 1.1 待办 | 拆分 8 个超过 1,700 行的非 MAD 超大文件（须在发布窗口同步更新发布清单）。 |
| `B3` | 音频播放引擎 | **已实现并验证** | 在 `qt_ui/audio_player.py` 新增 Windows 原生 `winmm.dll`（`waveOut`）内存直播 PCM 后端 `_WinMMWaveOutPlayer`（零临时 `.wav` 文件、支持实时硬件音量 `waveOutSetVolume`、无设备或测试 mock `winsound` 时自动回退 `winsound`）；支持 0.5× / 0.75× / 1.0× / 1.25× 保留音高倍速并接入第 4 步与第 5 步音量滑块及倍速选择。 |
| `B4` | 预览体验 | **已实现并验证** | 在 `nico_renderer.py` 新增 `VideoPreviewStream`，第 5 步 `Studio.start_play()` 播放带背景视频时开启单条 15 fps 受控 FFmpeg rawvideo 管道持续供帧（按播放时钟限速防超前、GUI 线程按需转 `QImage`、`stop_play()`/`cleanup()` 立即终止进程）；暂停与拖动保持单帧精确定位。 |
| `B5` | 样式与多歌手链路 | **已实现并验证** | `n3_model.save_n3proj()` 支持 `singer_roles`，为各声部与行内和声自动追加 `LyricsFonts` 画刷预设并按行/括号段写入 `FontIndex`；`ae_lyrics.build_ae_timeline()` / `write_ae_jsx()` 支持 `nico_config`，同步生成 `ADBE Ramp` 渐变、`_OuterEdge` 双描边、`ADBE Drop Shadow` 投影与间奏 `●` 倒数提示点图层（样式预设 v2 格式统一留待发版后评估）。 |
| `B6` | 渲染性能 | **已实现并验证** | 在 `nico_renderer.py` 新增 `detect_hw_h264_encoders()`（真机 64×64 2 帧实测）、`resolve_h264_encoder()` 与 `h264_encode_args()`，支持 `libx264` / `auto` / `h264_nvenc` / `h264_qsv` / `h264_amf`；接入 `nico_renderer.py` CLI (`--encoder`)、`delivery.py`（NicoKara 与 ASS 均支持，且 `auto` 硬件失败自动回退 `libx264`）与第 7 步 `Delivery` 异步探测下拉框。 |
| `B7a` | 批量执行队列 | **已实现并验证** | 在 `batch_projects.py` 新增 `discover_batch_projects()`、`run_batch_projects()` 与 CLI `run` 子命令，支持对批量工程顺序执行伴奏分离 / 自动打轴 / 导出 ASS / SRT / VTT，带暂停、取消、单曲错误隔离与 `batch_run_state.json` 断点续跑；接入 `qt_ui/workflow_tools.py::BatchProjects` 弹窗队列面板。 |
| `B7b` | 分离模型扩展 | 1.1 待办 | 在第 2 步可选接入 RoFormer 音频分离模型（需新增模型清单、下载源与校验哈希）。 |
| `B8` | UI 一致性 | **已实现并验证** | 在 `qt_ui/theme.py` 的 `build_stylesheet()` 中为 `QMessageBox`、`QMessageBox QLabel` 与 `QMessageBox QPushButton`（含 `:default` 主色调按钮）补齐暗/浅色液态玻璃样式，配合 `_DialogChromeFilter` 自动适配 Windows DWM 标题栏与圆角。 |
| `F4` | 归档与多格式字幕 | **已实现并验证** | 在 `karaoke.py` 新增 `make_srt` / `write_srt`、`make_vtt` / `write_vtt`、`build_description_timestamps` 及对应 CLI；在 `workflow_state.py` 新增 `export_project_archive()`（去重相对路径打包 + SHA-256 清单）与 `import_project_archive()`（防路径穿越/符号链接安全解压并自动重连路径），接入第 1 步与第 5 步菜单。 |

---

## 五（续）、环境与模型下载引导升级（已完成 E1 / E2 / E3）

| 编号 | 类别 | 状态 | 说明 |
| --- | --- | --- | --- |
| `E1` | 一键 AI 模型下载与镜像回退 | **已实现并验证** | 升级 `model_kit.py`：新增 `ALL_MODELS`、`MODEL_LABELS`、`HF_MIRROR`、`MIRRORS`、`candidate_urls()`、`missing_models()`、`missing_size_mb()`；对 HuggingFace 上的 `kaiwa-kana-ctc` 与 `vocab.json` 自动支持 `hf-mirror.com` 镜像回退（及 `UTATSUMUGI_HF_MIRROR` 环境变量自定义优先镜像），严格保持字节数 + SHA-256 校验与原子落盘；新增 `cancelled` 回调支持，取消或失败时立即清理临时文件。同步接入第 1 步「下载缺失模型 / 取消下载」与 `can_close()` 保护、第 2 步伴奏/和声下载取消透传，以及第 4 步自动打轴缺少 CTC 模型时的三选弹窗（自动下载后高精度打轴 / 暂不下载改用声学粗对齐 / 取消）。 |
| `E2` | 外部软件官方下载页直达 | **已实现并验证** | 在 `workflow_state.py` 的 `ToolSpec` 与 `detect_environment()["tools"]` 中为全部 8 款外部软件（SUG、Lin-K Lyrics、RhythmicaLyrics、NicoKara Maker 3、AE、PR、DaVinci Resolve、Audition）补齐官方下载页链接与 `tool_download_url()`；第 1 步外部软件栏新增「官方下载页」按钮，通过系统浏览器直达官网（不静默下载/安装第三方闭源软件）。 |
| `E3` | 运行环境缺失引导与启动脚本增强 | **已实现并验证** | 在 `workflow_state.py` 新增 `PORTABLE_RELEASE_URL`、`RUNTIME_DOWNLOAD_URLS` 与 `runtime_guidance()`（检测非便携 Python、缺失 FFmpeg、缺失 ONNX Runtime、CPU-only 推理与缺失 AI 模型）；第 1 步新增缺失提示条与「获取环境 ▾」弹出菜单（完整便携压缩包 GitHub Releases、一键下载缺失模型、FFmpeg 官方构建、Windows DirectML GPU 加速说明、打开本地 `models/` 目录）；同步增强 `启动歌紡ぎ.cmd` 与 `启动歌词助手.cmd`（保持 UTF-8 CRLF 逐字节一致），在缺少 `runtime\python.exe` 时输出中英文指引与 Releases 链接，并支持按 `Y` 直接打开便携包下载页。 |

---

## 六、修复记录与验证结果

### 本轮实施变更文件清单（均在非 MAD 范围，未触碰 `mad/*` 及 `docs/ROADMAP.md`）
- **Tier 1a（N1–N4）**：`nle_launcher.py`、`qt_ui/pages.py`、`qt_ui/karaoke_studio.py`、`qt_ui/widgets.py`
- **Tier 1b（N5–N7）**：`启动歌紡ぎ.cmd`、`启动歌词助手.cmd`、`workflow_state.py`、`app.py`、`song_runner.py`、`qt_ui/pages.py`
- **Tier 2a（N8 + 顺带发现的两处实机隐患）**：`ort_backend.py`、`separate.py`、`backing_vocals.py`、`singing.py`、`multilang_align.py`、`auto_timing.py`、`qt_ui/timing_editor.py`、`qt_ui/pages.py`、`qt_ui/video_audio.py`
  - 额外修复 1：`AudioPage._start_primary_separate()` 开启「已有官方伴奏」导入模式时，原先未解包 `separate.import_instrumental()` 返回的单元素元组 `(Path(...),)`，导致 `ctx.instrumental_audio` 写入字符串 `"(WindowsPath('...'),)"`；现已正确解包并加入回归断言。
  - 额外修复 2：`qt_ui/video_audio.py:165` 在 FFmpeg 写完音轨后直接调用 `staged.replace(wav)`，在 Windows Defender 瞬态扫描占用下会触发 `[WinError 5] 拒绝访问`；现已改用 `atomic_files.retry_windows_lock` 包装替换与异常回滚清理。
  - 额外保护：`ort_backend.infer()` 现显式优先放行 `InterruptedError`，避免用户取消 GPU 推理时误触发 CPU 回退重跑；`nle_merge.export_merged_pr_bundle()` 已内置 `cancelled`/`progress` 参数，本轮已完整接入 `ExportPage` 取消按钮、实时进度显示与 `can_close()`。
- **Tier 2b（N9）**：`workflow_state.py`、`nle_launcher.py`、`audio_drift.py`、`delivery_audit.py`、`subtitle_pixels.py`（`karaoke.py` 与 `portable_check.py` 保持原有独立结构不变）
- **Tier 3（1.1 全部非冲突项 `B3` / `B4` / `B5` / `B6` / `B7a` / `B8` / `F4`）**：`qt_ui/theme.py`、`nico_renderer.py`、`delivery.py`、`karaoke.py`、`workflow_state.py`、`n3_model.py`、`ae_lyrics.py`、`qt_ui/audio_player.py`、`qt_ui/timing_editor.py`、`qt_ui/karaoke_studio.py`、`batch_projects.py`、`qt_ui/workflow_tools.py`
- **环境与模型下载引导升级（`E1` / `E2` / `E3`）**：`model_kit.py`、`backing_vocals.py`、`workflow_state.py`、`qt_ui/pages.py`、`qt_ui/timing_editor.py`、`启动歌紡ぎ.cmd`、`启动歌词助手.cmd`
- **无用测试文件清理**：
  - 删除临时测试目录下本轮产生的 6 个测试子目录（`non-mad-audit-20261221` 及 `v2`–`v6`）；
  - 清理工作区 4 处过期 `__pycache__` 目录（根目录、`qt_ui/`、`mad/`、`tools/token_meter/`）；
  - 保留仓库全部 44 个 `test_*.py` 活跃单元测试模块（均被 `tools/run_tests.py` 自动发现及 Codex 1.0 全量回归覆盖）及 Codex 证据目录与 `mad/check/` 样本库。
- **新增离线回归测试**：
  - `test_workflow_fixes.py` 共新增 9 组专项用例（覆盖 `N1`–`N9`、`B3`、`B4`、`B5`、`B6`、`B8`、`F4` 与 `E1`–`E3`）
  - `test_batch_projects.py` 新增 2 组批量队列执行/断点续跑/暂停取消用例（覆盖 `B7a`）

### 回归测试结果
- 全套非 MAD 17 模块复核：`.\runtime\python.exe -B -X utf8 tools\run_tests.py test_batch_projects test_ae_lyrics test_karaoke test_workflow_fixes test_song_runner test_video_audio test_release_readiness test_portable_check test_delivery_audit test_nico_studio_and_nle test_multilang_marquee_nle test_settings test_timing_review test_audio_drift test_subtitle_pixels test_gm_integration test_studio_native_qc` -> `Ran 162 tests in 78.870s — OK`
- `E1`–`E3` 新增后 8 模块回归验证：`.\runtime\python.exe -B -X utf8 tools\run_tests.py test_release_readiness test_portable_check test_workflow_fixes test_nico_studio_and_nle test_timing_review test_settings test_song_runner test_batch_projects` -> **`Ran 104 tests in 46.828s — OK`**（并实机通过 `cmd.exe` 验证了 `.cmd` 缺失 `runtime/` 分支的中英文提示与退出码 `1`）。
- 顺带性能修复：排查连跑时发现 `qt_ui/theme.py` 的 `_DialogChromeFilter.eventFilter` 在高频事件上先做 `isinstance(obj, QDialog)` 且 `apply_to_app()` 在样式表未变化时也会重复全量重排；已优化为先判断事件类型、样式表相同时跳过 `setStyleSheet`，并在离屏测试下跳过 `Delivery` 的后台 FFmpeg 探测线程。
