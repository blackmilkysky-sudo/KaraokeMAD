# 歌词意象与镜头对照表（CueReviewDialog）交接文档

> **当前状态**：已完成**单独验证**（尚未接入主工作站与编辑器，主界面接线与时间线应用由 Astra 负责）。本任务仅编写以下 3 个文件，未改动 `qt_ui/shot_review.py`、`mad/`、主界面、主题、工程或素材：
>
> - 组件实现：[qt_ui/cue_review.py](../qt_ui/cue_review.py)
> - 自动化测试：[test_cue_review.py](../test_cue_review.py)
> - 本交接文档：[docs/CUE_REVIEW_HANDOFF.md](CUE_REVIEW_HANDOFF.md)

---

## 1. 公共接口与数据契约

### 1.1 类签名与返回值

```python
from qt_ui.cue_review import CueReviewDialog

dialog = CueReviewDialog(project, library, report, parent=None)
```

- **输入（严格只读）**：
  - `project`: `mad_project.json` 字典（兼容旧版 `timeline.json` 及 `None` / `{}`）。
  - `library`: `library.json["shots"]` 字典（若传入包含 `"shots"` 的顶层字典也可兼容读取）。
  - `report`: `quality.json` / `qc.json` 字典（旧工程缺少 `lyric_cues` 时正常展示空状态）。
- **输出（JSON 可序列化）**：
  - `dialog.replacements`: `dict[str, str]`，形如 `{"c020": "1-153"}`。仅包含相对原片段实际发生更换且可编辑的片段；同一片段至多 1 条替换；取消/关闭/「仅跳转不换镜」时恒为 `{}`。
  - `dialog.selected_frame`: `int | None`，接受时等于当前选中事件的时间线 `frame`（支持只跳转不换镜）；无选中或取消时为 `None`。
  - `dialog.frame_selected`: `QtCore.Signal(object)`，左侧切换选中事件时发出对应 `frame`（`int | None`）。

### 1.2 公开方法

| 接口 | 说明 |
| :--- | :--- |
| `dialog.visible_events() -> list[dict]` | 返回当前左侧列表可见的事件摘要（按时间升序）。 |
| `dialog.visible_candidates() -> list[str]` | 返回当前右侧候选列表的镜头编号（按优先级排序）。 |
| `dialog.compute_candidates(event)` | 只读计算指定事件的同标签可用候选与排除计数。 |
| `dialog.set_filter(mode)` / `set_only_unmatched(bool)` | 切换筛选：`"all"` / `"unmatched"` / `"vetoed"` / `"replaced"`。 |
| `dialog.set_tag_filter(tag)` / `set_search_text(text)` / `reset_filters()` | 按意象标签、原词/标签/镜头号/片段 ID 检索或重置筛选。 |
| `dialog.select_event(row) -> bool` | 选中左侧第 `row` 条可见事件。 |
| `dialog.veto_current(vetoed=True) -> bool` | 否决或恢复当前事件的「标签命中」状态（不影响原工程，仅标记需换镜并在「仅未匹配」下可见）。 |
| `dialog.stage_replacement(clip_id, shot_id) -> bool` / `stage_selected_candidate() -> bool` | 为指定片段暂存换镜；锁定片段、锁定轨道、非默认速度片段、跳过镜头、长度不足或用途冲突时返回 `False`。 |
| `dialog.revert_current_clip()` / `undo_replacement()` / `clear_all_replacements()` | 撤回当前片段、撤销上一步（`Ctrl+Z`）或清空全部暂存换镜。 |
| `dialog.jump_to_current()` | 以「仅跳转不换镜」方式接受弹窗（`replacements == {}`，`selected_frame == current.frame`）。 |
| `dialog.collect_replacements() -> dict[str, str]` | 获取当前暂存替换的深拷贝字典。 |

---

## 2. 核心规则与视觉实现

1. **明确「标签命中」与人工否决**：
   - `matched=True` 一律标为「标签命中」，详情区明确提示「仅标签一致，请目检画面」，并提供「否决命中 / 取消否决」按钮。
   - 展示具体时间（`MM:SS.cc` 与 `F...`）、原词、`precision`（`word`→逐字时刻、`line`→行首时刻、`manual`→手动指定）、当前镜头及标签依据。
2. **候选过滤与排序**：
   - 跳过当前片段已用原镜头、`vision.skip`、源帧长度不足（按 `math.ceil(clip.length * cand_fps * speed / project_fps - 1e-7)` 计算）、指定素材用途冲突（`skip` / `intro` / `outro` / `at` 跨槽位冲突）。
   - 排序优先级：非临近重复与非临近相似（±5 段 / ±15 秒及 dHash 汉明距 ≤ 5）优先 → 已有角色标记（`target=True`，人工优先）优先 → 使用次数少与距离更远优先 → 无文字/黑白帧优先 → 相似度高优先 → 自然编号序。
   - 缩略图直接复用 `qt_ui.shot_review.resolve_thumbnail_spec`（未修改 `shot_review.py`），无拼图缓存时优雅降级为文本占位，不启动 FFmpeg 解码。
3. **只读保护与同片段多事件**：
   - 已锁定片段（`clip["locked"]`）、锁定轨道（`track["locked"]`）、非默认速度片段（`abs(speed - 1.0) > 1e-6`）或缺失片段均以只读横幅提示并禁用换镜按钮，但保留候选浏览与「仅跳转不换镜」。
   - 同一片段命中多个歌词事件时，横幅显示共享事件数与同片段其他标签，任何事件下暂存的替换都会覆盖该片段唯一替换项并同步刷新所有关联事件。

---

## 3. 建议接入示例（供 Astra 参考）

> 以下为建议接线代码，当前尚未写入主编辑器或质检弹窗。

```python
from copy import deepcopy
from PySide6 import QtWidgets
from qt_ui.cue_review import CueReviewDialog

dlg = CueReviewDialog(
    deepcopy(self.session.project),
    deepcopy(self.shot_library),
    deepcopy(self.last_quality_report),
    parent=self,
)
if dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted):
    if dlg.replacements:
        ops = [
            {"op": "replace_shot", "clip_id": cid, "shot": sid}
            for cid, sid in dlg.replacements.items()
        ]
        self.session.apply_ops(ops)
        self._refresh_timeline()
    if dlg.selected_frame is not None:
        self.seek_frame(dlg.selected_frame)
```

需要 Astra 对接确认的字段/行为：
- 若替换后希望按 `mad/workflow.py` 将源镜头中点对齐到歌词触发帧（而非 `replace_shot` 默认居中），可在应用 `replacements` 时根据对应 `lyric_cues` 的 `frame` 计算 `op["frame"]`。
- 替换完成后建议提示或触发重新质检，以刷新 `quality.json` 中的 `lyric_cues` 与 `cue_matches`。

---

## 4. 测试结果与截图验证方法

### 4.1 自动化单元测试

```powershell
.\runtime\python.exe -X utf8 -m unittest test_cue_review -v
```

结果：**8 / 8 项全部通过（OK）**。

| 用例 | 覆盖范围 | 结果 |
| :--- | :--- | :--- |
| `test_chronological_order_filters_search_and_veto` | 时间排序、`word`/`line`/`manual` 精度、显式「标签命中」标注、人工否决、仅未匹配、按标签与中日文原词检索 | PASS |
| `test_candidate_ranking_and_exclusions` | 角色标记优先、临近精确重复与相似构图排后、跳过 `vision.skip`/长度不足/`intro`/`outro`/`at` 冲突、拼图缩略图复用与缺失文本降级 | PASS |
| `test_multi_event_same_clip_single_replacement_and_revert` | 同片段多事件提示、单片段单替换覆盖、撤销/撤回、JSON 序列化输出、输入对象零改动 | PASS |
| `test_locked_clip_locked_track_and_speed_readonly` | 锁定片段、锁定轨道、非默认速度片段只读保护及只读状态仍可仅跳转 | PASS |
| `test_jump_only_discards_staged_replacements_and_cancel_clears_all` | 「仅跳转不换镜」清空替换并保留 `selected_frame`、取消清空两项输出 | PASS |
| `test_empty_library_missing_tag_and_legacy_without_lyric_cues` | 旧工程无 `lyric_cues`、空镜头库、事件无标签的空态处理 | PASS |
| `test_large_list_1700_and_theme_lifecycle_safety` | 1,700 事件 / 1,700 镜头虚拟列表响应与深浅主题切换及销毁后零 `RuntimeError` | PASS |
| `test_readonly_sample_project_smoke` | 只读加载 `mad/check/20261214_103134_200339` 真实 7 项意象与 538 镜头库验证 | PASS |

### 4.2 独立演示与 125% 缩放截图验证

- 独立交互演示（使用临时目录合成数据与合成拼图，不依赖真实素材）：
  ```powershell
  .\runtime\python.exe -X utf8 qt_ui/cue_review.py
  ```
- 已通过离屏 `QT_SCALE_FACTOR=1.25` 渲染验证（`1220×740`，`dpr=1.25`）布局无裁切；本地人工截屏检查可在 PowerShell 设置 `$env:QT_SCALE_FACTOR='1.25'` 后运行上述演示命令核对浅色/深色与筛选条换行表现。

---

## 5. 未完成项（需主界面集成阶段完成）

- 主编辑器与质检面板入口按钮接线及 `replace_shot` 批量应用（Astra 负责）。
- 应用替换后与时间线撤销栈、`quality.inspect()` 刷新及歌词拼图导出的联调验收。
