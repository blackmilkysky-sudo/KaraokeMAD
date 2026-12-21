# 镜头复核弹窗（ShotReviewDialog）交接文档

> **当前状态**：主窗口与编辑器接线已由 Astra 完成（见 [qt_ui/mad_editor.py](../qt_ui/mad_editor.py) 与 `TimelineSession.review_shots()`）。本轮仅修改以下 3 个文件，未改动 `mad/`、主编辑器、主题、工程或素材，也未新增依赖：
>
> - 组件实现：[qt_ui/shot_review.py](../qt_ui/shot_review.py)
> - 自动化测试：[test_shot_review.py](../test_shot_review.py)
> - 本交接文档：[docs/SHOT_REVIEW_HANDOFF.md](SHOT_REVIEW_HANDOFF.md)

---

## 1. 公共接口与数据契约（保持向后兼容）

### 1.1 类签名与核心属性

```python
from qt_ui.shot_review import ShotReviewDialog

dialog = ShotReviewDialog(project, library, parent=None)
```

- 继承自 `PySide6.QtWidgets.QDialog`，沿用 [docs/UI_DESIGN_STANDARD.md](UI_DESIGN_STANDARD.md) 的白蓝毛玻璃主题（`qt_ui.theme.THEME`），支持深/浅色实时切换与 125% 高分屏缩放。
- **输入只读**：`project`（`mad_project.json` 字典，兼容旧版 `timeline.json` 与空字典/`None`）与 `library`（`library.json["shots"]` 字典）在弹窗生命周期内**绝不修改**，也**不写**工程文件、`library.json`、`job.json` 或任何素材目录文件。
- **输出结果**：
  - `dialog.overrides`: `dict[str, dict[str, Any] | None]` —— 仅在 `Accepted` 后产出，只包含本轮用户改动过的镜头；取消（`Rejected` / `Esc` / 关闭窗口）时恒为 `{}`。正常改动项为仅含 `target` / `tags` / `skip` / `note` 的 JSON 兼容字典（严格保证 `target`/`skip` 为 `bool`、`tags` 为 `list[str]`，不输出 `"target": null`）；恢复自动的项值为 `None`（JSON `null`）。
  - `dialog.selected_shot`: `str` —— 当前选中的镜头编号（如 `"1-64"`），空工程或无选中时为 `""`，供编辑器定位。
  - `dialog.shot_selected`: `QtCore.Signal(str)` —— 选中镜头变化信号。

### 1.2 公开方法与辅助函数

| 接口 | 说明 |
| :--- | :--- |
| `dialog.select_shot(shot_id, ensure_visible=False) -> bool` | 选中指定镜头；传入 `ensure_visible=True` 时若被筛选隐藏则自动重置筛选并定位（编辑器接线已使用）。 |
| `dialog.request_hd_frame(position="mid") -> bool` | 按需异步解码当前选中镜头的清晰帧（`position` 可取 `"first"` / `"mid"` / `"last"`）；命中缓存时立即显示，无选中或帧范围/路径无效时展示清晰错误提示并返回 `False`。 |
| `dialog.set_filter(mode)` | 切换筛选：`"all"` / `"on_timeline"` / `"matched"` / `"review"` / `"no_face"` / `"skipped"` / `"modified"`。 |
| `dialog.set_search_text(text)` / `dialog.reset_filters()` | 设置关键词搜索（与任意筛选同时生效）或重置筛选。 |
| `dialog.visible_shots() -> list[str]` | 返回当前列表显示的镜头编号（按 `(素材序号, 镜头序号)` 自然数值排序）。 |
| `dialog.collect_overrides()` | 返回本轮待提交的改动字典副本。 |
| `dialog.mark_current_target(bool)` / `mark_current_skip()` / `restore_current_auto()` / `set_current_tags(tags)` | 对当前镜头执行复核与标签更新。 |
| `resolve_thumbnail_spec(video_path, shot_key)` | 解析拼图页路径与裁切原点 `(sheet_path, x, y, page_num)`。 |
| `compute_shot_frame(start, end, position="mid") -> int \| None` | 计算半开区间 `[start, end)`（`end` 为排他端点）对应的合法帧号：`first = start`、`mid = (start + end - 1) // 2`、`last = end - 1`；`end <= start` 或缺失时返回 `None`。 |
| `build_ffmpeg_frame_command(ffmpeg_exe, video_path, frame_index, fps, target_width=800) -> list[str]` | 构造参数列表分离的本地 FFmpeg 单帧抽帧命令（输出至 stdout PNG 管道，零落盘）。 |

---

## 2. 本轮新增与优化要点

### 2.1 右侧按需清晰帧解码（解决 128×72 放大模糊问题）

- **左栏不变**：继续采用 `QListView` + `QAbstractListModel` + `QStyledItemDelegate` 视口惰性加载同目录 `<stem>_<page>.jpg`（10×8 网格、128×88 格、顶部 128×72 画面，LRU 8 页 / 320 张缓存）。
- **右侧即时缩略图 + 按需高清帧**：
  - 切换镜头时立即显示 `128×72` 拼图缩略图，不自动启动解码，避免快速翻阅 538 个镜头时触发大量进程；
  - 提供明确操作栏：**「查看清晰帧」**（默认取中间帧）与 **「首帧 / 中间 / 末帧」** 切换（快捷键 `H` 查看清晰帧），严格遵循 `end` 排他端点规则；
  - 调用已有本地 FFmpeg（`imageio_ffmpeg.get_ffmpeg_exe()`，回退 `shutil.which("ffmpeg")`），参数列表分离、`CREATE_NO_WINDOW` 隐藏窗口、`-vf scale=800:800:force_original_aspect_ratio=decrease:flags=lanczos` 等比缩放到约 800px、`-f image2pipe -vcodec png -` 直接经内存管道返回 `QImage`，**不写素材目录、不上传**；
  - HiDPI 绘制适配 `devicePixelRatioF()`，在 125% 缩放下以物理像素呈现清晰帧，可清晰辨认眼睛、发饰、字幕、路牌与台标；
  - 在查看清晰帧时点击「标为主角 / 非主角 / 跳过 / 恢复自动」或修改标签，会保留当前清晰帧不被缩略图冲掉。
- **异步安全、缓存与资源控制（`_AsyncFrameDecoder`）**：
  - 懒启动单后台线程（并发上限 1），最新请求覆盖排队项并立即终止已被取代的旧 FFmpeg 子进程；
  - 有界 LRU 缓存上限 **24 帧**（`HD_CACHE_MAX_ITEMS = 24`）；
  - 每次切镜、切帧位或关闭窗口都会递增 `_hd_req_id`，异步回调严格校验 `req_id` 与 `selected_shot`，**彻底丢弃过期异步结果**；
  - 关闭/取消/确认（`done()`）时断开信号、终止活跃子进程、唤醒并 `join` 后台线程、释放缓存，无崩溃、无残留 `ffmpeg.exe` 进程；
  - 源视频缺失、帧范围无效或 FFmpeg 解码失败时展示明确错误状态，同时保留缩略图并允许继续复核与确认。

### 2.2 「已上时间线」筛选与使用统计

- 读取 `project["tracks"]["video"][*]["clips"]`（旧版 `timeline.json` 回退 `cuts`）中的 `shot` 与 `start`，按工程帧率统计每个镜头的**总使用次数**与**首次使用时间**。
- 新增独立筛选胶囊 **`已上时间线`**（`on_timeline`），与 **`已匹配`**（`matched`，仅表示角色匹配）严格区分、互不混为一类；两者均可与关键词搜索同时组合过滤。
- 左侧列表项以独立淡蓝胶囊展示 `已用 MM:SS.cc`（多次使用附 `×N`），右侧详情区设独立「时间线使用」行：已用显示 `已使用 N 次 · 首次 MM:SS.cc (F...)`，无对应片段时明确显示 **`未使用`**。
- 若 `vision` 中存在 `other_similarity`（Astra 新增排除参考相似度），在参考图相似度行一并展示为辅助参考（仍不使用 `%` 或「概率」字样）。

### 2.3 125% 高分屏布局优化

- 顶部 7 个筛选胶囊改用 `_FlowLayout` 自动换行，窄宽与 125% 缩放下无横向裁切。
- 调整左右分栏默认比例为 `42% / 58%`（`1240×750`），并将「标为主角 / 非主角 / 跳过 / 恢复自动」与标签编辑区置于清晰预览图与控制条正下方，125% 缩放下无需滚动即可一眼看清清晰帧并直接完成复核标记；「镜头信息与备注」卡片紧随其后并支持平滑滚动。

---

## 3. 已完成接线现状（由 Astra 负责维护）

原首版交接文档中的「待接线」事项已全部由 Astra 完成，当前主工程接线链路如下：

1. **入口与初始化**：[qt_ui/mad_editor.py](../qt_ui/mad_editor.py) 打开 `ShotReviewDialog(deepcopy(self.session.project), deepcopy(self.shot_library), self)`，若左侧镜头库已有选中项则调用 `dialog.select_shot(selected, ensure_visible=True)`。
2. **确认与持久化**：对话框返回 `Accepted` 后，编辑器调用 `self.session.review_shots(self.shot_library, dialog.overrides)`（内部经 `mad/shot_vision.py:merge_reviews()` 与 `review_library()` 写入 `project["metadata"]["vision"]["shots"]`，恢复自动利用 `automatic_vision` 还原，支持 `TimelineSession` 撤销/重做；`library.json` 与 `job.json` 保持快照不变，保存工程即持久化标记）。
3. **定位回显**：确认后编辑器自动在镜头库定位到 `dialog.selected_shot` 并刷新界面。

---

## 4. 测试与验证结果

### 4.1 自动化单元测试

执行命令（临时目录 + 模拟取帧 + 损坏/缺失媒体实测）：

```powershell
.\runtime\python.exe -X utf8 -m unittest test_shot_review -v
```

结果：**12 / 12 项全部通过（OK）**，stderr 零报错。

| 用例 | 覆盖范围 | 结果 |
| :--- | :--- | :--- |
| `test_compute_shot_frame_exclusive_end_and_ffmpeg_command` | `[start, end)` 排他端点首/中/末帧边界（含 1 帧、2 帧、空区间、倒置、负值、缺失）及 FFmpeg 参数列表构造 | PASS |
| `test_hd_frame_on_demand_positions_cache_and_preserve_on_edit` | 选镜先显缩略图零解码、点击「查看清晰帧」取中间 800×450 帧、首/末帧切换、LRU 缓存命中、标记/改标签保留清晰帧、切镜复位缩略图 | PASS |
| `test_hd_frame_stale_async_discard_and_close_safety` | `threading.Event` 确定性模拟慢解码 + 快速切镜验证过期异步结果彻底丢弃，以及解码进行中关闭/取消对话框无崩溃无卡死 | PASS |
| `test_hd_frame_missing_media_and_decode_failure_fallback` | 源视频缺失、损坏视频触发真实本地 FFmpeg 失败、无效帧范围时的错误提示、保留缩略图继续复核确认、素材目录零写入 | PASS |
| `test_timeline_filter_usage_counts_and_distinct_from_matched` | 多视频轨 `tracks.video[].clips` 统计首次时间与使用次数、「已上时间线」与「已匹配」严格区分、叠加关键词搜索、「未使用」展示、`select_shot(..., ensure_visible=True)` | PASS |
| `test_thumbnail_spec_and_lazy_loading` | 拼图页坐标换算、仅裁切顶部 128×72、单格 128×88 静图、分页渐进懒加载 | PASS |
| `test_search_and_filters` | 自然编号排序、已匹配/待复核/无人脸筛选、编号/标签/角色/多关键词搜索、零命中重置 | PASS |
| `test_detail_fields_and_similarity_not_probability` | 来源文件名、时间帧区间、参考图相似度（不含 `%` 与「概率」）与备注展示 | PASS |
| `test_overrides_contract_restore_auto_and_cancel` | `overrides` 仅含本轮改动、恢复自动为 `null`、取消清空、传入字典深度只读且零落盘、`selected_shot` 返回 | PASS |
| `test_empty_no_model_no_thumbnail_and_legacy_project` | 空工程/`None`、无视觉模型、缺失/损坏拼图、旧版 `timeline.json` | PASS |
| `test_tag_chips_and_keyboard_shortcuts` | 标签胶囊移除、常用标签切换、非输入焦点快捷键不劫持文本框 | PASS |
| `test_theme_toggle_lifecycle_safety` | 弹窗打开期间及销毁回收后切换深/浅色主题零 `RuntimeError` | PASS |

### 4.2 真实 538 镜头项目与 125% 缩放只读验证

- 只读加载 [mad/check/20261214_101246_345589/mad_project.json](../mad/check/20261214_101246_345589/mad_project.json) 与同目录 `library.json`（538 镜头、123 片段）：
  - 首屏仅惰性加载 1 张拼图页（`loaded_sheets_initial = 1`）；
  - `已上时间线` 筛选准确统计 `123`，与 `已匹配`（`36`）完全独立；
  - 选中 `1-64` 点击「查看清晰帧」，本地 FFmpeg 异步解码出 `800×450` 清晰帧（`F7071`），同时显示 `已使用 1 次 · 首次 00:00.00 (F0)` 与 `0.901（排除参考 0.885）`。
- 在 `100%`（`1240×750`）与 `125%`（`QT_SCALE_FACTOR=1.25`，含 `1240×750` 与 `960×640` 紧凑尺寸）离屏实测渲染，确认按钮、7 项筛选胶囊、清晰预览、标签胶囊与右侧滚动条均无裁切与重叠。

---

## 5. 待验证项与可选接口建议（供 Astra 参考）

1. **待人工交互验证**：
   - 在真实桌面窗口（Windows 10/11 125% 与 150% 显示器缩放）下通过编辑器主入口实测连续点击「首帧 / 中间 / 末帧」、快速方向键切换与长路径/长备注滚动手感；
   - 在编辑器中确认复核后验证 `Ctrl+Z` / `Ctrl+Y` 撤销重做与「另存选材方案 → 重新初剪」端到端闭环。
2. **可选后续增强建议（超出本轮 3 文件范围，供 Astra 评估）**：
   - 若希望在主编辑器中点击「镜头复核」确认后不仅选中镜头库，还能一键跳转到时间线上该镜头的首次使用位置，可在 `mad_editor.py` 根据 `dialog.selected_shot` 查找 `V1` 中对应 `clip["start"]` 并调用 `seek_frame()`（无需修改 `ShotReviewDialog` 接口）。
   - 若后续需要支持在高清帧上直接放大至独立弹窗查看 1:1 原图或对比排除参考图，可作为后续增量扩展加入，不影响现有 `ShotReviewDialog` 契约。
