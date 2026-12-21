# 多人演唱与和声分色编辑（SingerRolesDialog）交接文档

> **当前状态**：已完成**单独验证**（尚未接入主工作站第五步与工程持久化，主界面接线由 Astra 负责）。本任务仅编写以下 3 个文件，未改动 `karaoke.py`、ASS/N3 导出器、主界面或主题：
>
> - 组件实现：[qt_ui/singer_roles.py](../qt_ui/singer_roles.py)
> - 自动化测试：[test_singer_roles.py](../test_singer_roles.py)
> - 本交接文档：[docs/SINGER_ROLES_HANDOFF.md](SINGER_ROLES_HANDOFF.md)

---

## 1. 公共接口与数据契约

### 1.1 类签名与返回值

```python
from qt_ui.singer_roles import SingerRolesDialog

dialog = SingerRolesDialog(lines, settings=None, parent=None)
```

- **输入（严格只读）**：
  - `lines`: `karaoke.parse_lrc(text)[0]` 返回的 `list[karaoke.Line]`（不含 `notes`）。以 `Line.number` 作为真实行标识，时间单位严格按**百分之一秒**解析（`MM:SS.cc`），自动跳过空白行，文本与 `runs` 完全只读。
  - `settings`: 可选既有 v1 分色配置字典（或 `None`）；输入对象永不原地修改，若包含非法颜色或悬空角色 ID 会在副本中安全回退并顶部提示。
- **输出（JSON 可序列化，与 `karaoke._role_styles()` 严格对齐）**：
  - 接受（`Accepted`）时 `dialog.settings` 为：
    ```json
    {
      "version": 1,
      "roles": [
        {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"}
      ],
      "assignments": {
        "12": "lead"
      }
    }
    ```
  - 取消或关闭时 `dialog.settings` 为 `None`。
  - 颜色全部规范化为大写 `#RRGGBB`；角色 `id` 稳定（改名不改 `id`）；`assignments` 键严格为非空行的 `str(Line.number)`，保证无悬空 `role_id`。

### 1.2 公开方法与工具函数

| 接口 | 说明 |
| :--- | :--- |
| `normalize_hex_color(value) -> str \| None` / `is_valid_hex_color(value) -> bool` | 校验并规范化 `#RRGGBB` 十六进制颜色。 |
| `format_centiseconds(cs) -> str` | 将 `karaoke.Line` 百分之一秒格式化为 `MM:SS.cc`。 |
| `has_bracket_harmony_hint(text) -> bool` | 识别括号和声建议（仅提示，不自动改分色或拆行）。 |
| `dialog.add_role(name=None, before=None, after=None)` | 新增带稳定 ID 的声部；颜色非法返回 `None`。 |
| `dialog.rename_role(role_id, new_name) -> bool` | 仅修改显示名称，保持稳定 `id` 不变。 |
| `dialog.update_role_colors(role_id, before=None, after=None) -> bool` | 校验并更新扫前/扫后色，非法格式返回 `False`。 |
| `dialog.delete_role(role_id, fallback_role_id=None) -> bool` | 删除声部；若仍被歌词行使用且未提供有效 `fallback_role_id` 则拒绝删除，避免悬空 ID；至少保留 1 个声部。 |
| `dialog.assign_lines(line_numbers, role_id) -> int` | 按真实行号批量分配声部，重复文本互不串行。 |
| `dialog.select_harmony_hint_lines() -> int` | 仅选中含括号建议行供人工核对，不自动修改声部。 |
| `dialog.undo()` / `revert_session()` / `reset_to_defaults()` | 逐步撤销（`Ctrl+Z`）、撤销本轮全部修改或恢复 4 项默认声部。 |
| `dialog.build_settings() -> dict` | 返回当前状态校验后的深拷贝配置。 |

---

## 2. 核心设计要点

1. **默认声部与无障碍标识**：内置「主唱 (`lead`)」「第二声部 (`second`)」「合唱 (`chorus`)」「和声 (`harmony`)」四项默认声部；歌词行和下拉菜单均以**双色圆点 + 左侧色条 + 声部文字**共同标识。
2. **括号和声仅建议**：含 `(...)` 或 `（...）` 的歌词行展示淡蓝「建议核对和声」标签，并提供「选中括号建议行」辅助选择，绝不静默分配或拆行，日文、假名与罗马音保持原样。
3. **单行扫色示意与职责边界**：右侧提供可拖动进度的单行卡拉 OK 扫色示意图，并明确注明「实际字幕与注音预览由主工作站负责」。
4. **虚拟化与主题安全**：左侧采用 `QListView` + `QAbstractListModel` + `QStyledItemDelegate`（1,700+ 行零卡顿）；对话框关闭时断开 `THEME.changed`，销毁后切换深浅主题无异常。

---

## 3. 建议接入示例（供 Astra 参考）

> 以下为建议接线代码，当前尚未写入第五步页面或工程持久化逻辑。

```python
from copy import deepcopy
from PySide6 import QtWidgets
import karaoke
from qt_ui.singer_roles import SingerRolesDialog

lines, _notes = karaoke.parse_lrc(lrc_text)
current_roles = deepcopy(ctx.extras.get("singer_roles"))
dlg = SingerRolesDialog(lines, settings=current_roles, parent=self)
if dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted) and dlg.settings is not None:
    ctx.extras["singer_roles"] = dlg.settings
    # 导出 ASS 或预览时传入：
    # ass_text, notes = karaoke.make_ass(lrc_text, style, singer_roles=ctx.extras.get("singer_roles"))
```

需要 Astra 对接确认的字段：
- 建议持久化字段：`ProjectContext.extras["singer_roles"]`（已与 `karaoke.make_ass(..., singer_roles=...)` 实测通过）。
- 若换用新 LRC 或删除歌词行后再次打开弹窗，弹窗会自动忽略失效旧行号并在确认时清理过期映射。

---

## 4. 测试结果与截图验证方法

### 4.1 自动化单元测试

```powershell
.\runtime\python.exe -X utf8 -m unittest test_singer_roles -v
```

结果：**6 / 6 项全部通过（OK）**。

| 用例 | 覆盖范围 | 结果 |
| :--- | :--- | :--- |
| `test_duplicate_text_non_contiguous_line_numbers_and_skip_empty` | 重复文本独立按行号分配、非连续行号、跳过空白行、括号和声仅提示不静默改动 | PASS |
| `test_centisecond_time_formatting_and_japanese_kana_romaji_verbatim` | 百分之一秒时间单位、日文/假名/罗马音原样保留与预览边界提示 | PASS |
| `test_settings_roundtrip_and_karaoke_make_ass_compatibility` | 新增/改名（稳定 ID）、JSON 往返及直连 `karaoke.make_ass(..., singer_roles=...)` 生成 `Singer1..3` 样式 | PASS |
| `test_delete_in_use_role_requires_fallback_and_prevents_dangling_ids` | 删除在用声部强制回退、拒绝非法/缺失回退、禁止删除最后声部与撤销恢复 | PASS |
| `test_illegal_colors_rejected_and_sanitized_on_load` | 非法颜色拒绝、输入坏配置安全净化（不改原字典）、界面非法色拦截确认 | PASS |
| `test_cancel_revert_reset_and_large_list_lifecycle` | 1,700 行列表、撤销本轮/恢复默认、取消返回 `None`、销毁后切主题零异常 | PASS |

### 4.2 独立演示与 125% 缩放截图验证

- 独立交互演示：
  ```powershell
  .\runtime\python.exe -X utf8 qt_ui/singer_roles.py
  ```
- 已通过离屏 `QT_SCALE_FACTOR=1.25` 渲染验证（`1180×720`，`dpr=1.25`）。

---

## 5. 未完成项（需主界面集成阶段完成）

- 第五步页面按钮入口、`ProjectContext.extras["singer_roles"]` 持久化与 ASS 实时背景预览联调（Astra 负责）。
- NicoKara 模板多声部映射（如未来需要）属于导出器范围，不在本弹窗职责内。


---

## 同行局部括号和声分色补充（2026-12-14）

- **向后兼容 v1 扩展字段**：`singer_roles` 新增可选字段 `"inline_harmony_role": "<role_id>"`（不设或为空时与原整行分色 100% 行为一致）。
- **`karaoke.py`**：新增 `bracket_harmony_spans(text)`（自动排除 `(CV.…)` / `(feat.…)` 等署名标注）；`make_ass` 在同一 `Dialogue: 0` 行内于括号边界精确插入 `{\1c&HBBGGRR&\2c&HBBGGRR&}`，并对附着标点（如 `た(`）拆分出零时长 `{\kf0}(` 保持百分之一秒总时长精确不变。实机 libass 像素断言已验证 `秘め続けた`（天蓝）与 `(見つけて)`（紫色）同行无串色。
- **`ae_lyrics.py`**：同步支持 `inline_harmony_role`，在 `build_ae_timeline` 输出 `inline_spans`（含字符前缀比例与颜色），在 `render_ae_jsx` 中以 ES3 兼容 `addSpanMasks` 生成局部裁剪蒙版层 `_HarmonyBefore_` / `_HarmonyAfter_`（仍需在真实 AE 实机验收）。
- **`qt_ui/singer_roles.py`**：在「单行颜色效果示意」下方新增「同行括号和声」下拉选择器，支持实时同行双色扫色示意、撤销/恢复、删除角色防悬空清理。
- **`style_presets.py`**：v1 跨曲预设同步保留并校验可复用的 `inline_harmony_role`（仍完全剥离原曲 `assignments`）。
