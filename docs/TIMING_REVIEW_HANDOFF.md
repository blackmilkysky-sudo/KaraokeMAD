# 逐字打轴疑点导航（TimingReviewDialog）交接文档

> **当前状态**：已完成**单独验证**（尚未接入主工作站第四步打轴编辑器，主界面接线由 Astra 负责）。本任务仅编写以下 3 个文件，未改动 `auto_timing.py`、`qt_ui/timing_editor.py`、主界面或主题：
>
> - 组件实现：[qt_ui/timing_review.py](../qt_ui/timing_review.py)
> - 自动化测试：[test_timing_review.py](../test_timing_review.py)
> - 本交接文档：[docs/TIMING_REVIEW_HANDOFF.md](TIMING_REVIEW_HANDOFF.md)

---

## 1. 公共接口与数据契约

### 1.1 函数与类签名

```python
from qt_ui.timing_review import collect_timing_issues, TimingReviewDialog

issues = collect_timing_issues(document, threshold=0.55)
dialog = TimingReviewDialog(document, threshold=0.55, parent=None)
```

- **输入（严格只读）**：
  - `document`: `auto_timing.TimedDocument`（时间单位为秒；复用 `TimedLine` 与 `TimedToken` 字段；绝不自动改轴或写回）。
  - `threshold`: 置信度复核阈值，默认 `0.55`。
- **`collect_timing_issues` 输出格式（JSON 可序列化列表）**：
  每项严格包含以下 6 个字段：
  ```json
  {
    "line": 0,
    "token": 1,
    "code": "overlap",
    "severity": "warn",
    "seconds": 1.2,
    "message": "字符「見」起点 (1.200s) 与前一字「夢」结束 (1.500s) 重叠 0.300s"
  }
  ```
  - `line`、`token` 均为**列表下标**（`0..len-1`），不依赖可能非连续的 `TimedLine.index`；行级问题 `token` 为 `None`；缺起点时 `seconds` 可为 `None`。
  - `severity` 为 `"error"`、`"warn"` 或 `"review"`。
- **弹窗输出**：
  - `dialog.location`: 接受时为 `(line_index, token_index_or_None)`；未选中或取消/关闭时为 `None`。
  - `dialog.issues`: 收集到的疑点列表。
  - `dialog.location_changed`: `QtCore.Signal(object)`，切换选中项时发出当前 `(line, token)` 或 `None`。

### 1.2 检查规则一览

| `code` | `severity` | 级别 | 触发规则与豁免条件 |
| :--- | :--- | :--- | :--- |
| `missing_time` | `error` | 整行 / 字符 | 整行缺轴输出 1 条行级项（`token=None`）；部分缺轴逐字符报告（缺起点时 `seconds=None`）。跳过空行与无时间戳占位行。 |
| `end_before_start` | `error` | 字符 | `end < start - 1e-6`。人工标记仍强制检查。 |
| `zero_duration` | `error` | 字符 | 非空普通演唱歌词 `abs(end - start) <= 1e-6`。空白、纯标点与占位读秒豁免；日文长音符 `ー`（`Lm`）仍按演唱字符检查。 |
| `order_reversed` | `error` | 字符 | 同一行内当前字符起点早于前一已打轴字符起点。人工标记仍强制检查。 |
| `overlap` | `warn` | 字符 | 同一行内当前字符起点早于前一字符结束（严格小于，精确相接 `prev.end == curr.start` 不报）。 |
| `out_of_range` | `error` | 字符 / 整行 | 负值或超出 `document.duration_sec`；当 `duration_sec <= 0`（未知歌曲总时长）时不报上界越界。 |
| `low_confidence` | `review` | 字符 | `confidence < threshold`；`manual=True`、空白、纯标点与占位读秒均免除。 |
| `cross_line_overlap` | `review` | 整行 | 本行起点早于前面行最大结束时间，仅提示「可能为合唱或重唱」（`token=None`）。 |

### 1.3 弹窗公开方法

| 接口 | 说明 |
| :--- | :--- |
| `dialog.visible_issues() -> list[dict]` | 返回当前筛选结果列表副本。 |
| `dialog.set_severity_filter(severity)` | 切换严重程度筛选：`"all"` / `"error"` / `"warn"` / `"review"`。 |
| `dialog.set_line_filter(line_index_or_None)` | 按行列表下标筛选。 |
| `dialog.set_time_range(min_sec, max_sec)` / `reset_filters()` | 按秒数区间筛选或重置全部筛选。 |
| `dialog.select_row(row)` / `select_next()` / `select_previous()` | 选中指定行或循环上下导航（快捷键 `F3` / `Shift+F3`）。 |

---

## 2. 建议接入示例（供 Astra 参考）

> 以下为建议接线代码，当前尚未写入 `qt_ui/timing_editor.py` 或主工作站第四步。

```python
from PySide6 import QtWidgets
from qt_ui.timing_review import TimingReviewDialog

dlg = TimingReviewDialog(self.doc, threshold=0.55, parent=self)
if dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted) and dlg.location is not None:
    line_idx, token_idx = dlg.location
    self._select_line(line_idx)
    if token_idx is not None:
        self.ribbon.set_line(self.doc.lines[line_idx], selected_idx=token_idx)
```

需要 Astra 对接确认的事项：
- 若编辑器内部当前按 `TimedLine.index` 以外的映射维护行顺序，请直接用 `self.doc.lines[line_idx]`（`location` 严格使用列表下标）。
- 建议在编辑器顶部工具栏调用 `collect_timing_issues(self.doc)` 汇总 `error / warn / review` 数量徽章，点击后打开本导航窗。

---

## 3. 测试结果与截图验证方法

### 3.1 自动化单元测试

```powershell
.\runtime\python.exe -X utf8 -m unittest test_timing_review -v
```

结果：**6 / 6 项全部通过（OK）**。

| 用例 | 覆盖范围 | 结果 |
| :--- | :--- | :--- |
| `test_manual_exempts_low_confidence_but_still_checks_legality` | 人工标记免除低置信度，但仍检查结束早于起点、零时长与同行倒序，且原文档零改动 | PASS |
| `test_long_notes_whitespace_punctuation_and_countdown_placeholders` | 3s+ 长音与 `ー` 正常通过，空白/纯标点/`3 2 1` 占位读秒不误报，零时长 `ー` 仍检出 | PASS |
| `test_partial_missing_empty_lines_and_duet_cross_line_overlap` | 空行跳过、整行缺轴（`token=None, seconds=None`）、部分缺轴、未知总时长不越界、重唱跨行重叠仅 `review` | PASS |
| `test_boundary_times_and_list_index_consistency` | `0.0`、`duration_sec`、精确相接、等于阈值零误报；`TimedLine.index` 非连续时严格使用列表下标 | PASS |
| `test_dialog_filters_navigation_location_and_cancel` | 严重程度/行/时间筛选、上一个/下一个导航、`location` 返回、取消与空文档返回 `None` | PASS |
| `test_large_list_1700_and_theme_lifecycle_safety` | 1,700 条疑点虚拟列表渲染与深浅主题切换及销毁后零 `RuntimeError` | PASS |

### 3.2 独立演示与 125% 缩放截图验证

- 独立交互演示：
  ```powershell
  .\runtime\python.exe -X utf8 qt_ui/timing_review.py
  ```
- 已通过离屏 `QT_SCALE_FACTOR=1.25` 渲染验证（`1160×700`，`dpr=1.25`）。

---

## 4. 未完成项（需主界面集成阶段完成）

- 第四步打轴工作台工具栏入口接线与接收 `dialog.location` 后的波形/音节条高亮滚动（Astra 负责）。
