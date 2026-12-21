# 单曲文件与输出健康检查（ProjectHealthDialog）交接文档

> **当前状态**：已完成**单独验证**（尚未接入主工作站第一、七步与 `ProjectContext`，主界面接线由 Astra 负责）。本任务仅编写以下 3 个文件，未改动 `workflow_state.py`、主界面、主题、工程或素材：
>
> - 组件实现：[qt_ui/project_health.py](../qt_ui/project_health.py)
> - 自动化测试：[test_project_health.py](../test_project_health.py)
> - 本交接文档：[docs/PROJECT_HEALTH_HANDOFF.md](PROJECT_HEALTH_HANDOFF.md)

---

## 1. 公共接口与数据契约

### 1.1 函数与类签名

```python
from qt_ui.project_health import inspect_manifest, ProjectHealthDialog

items = inspect_manifest(manifest, base_dir)
dialog = ProjectHealthDialog(manifest, base_dir, parent=None)
```

- **输入（严格只读）**：
  - `manifest`: `workflow_state.ProjectContext.to_dict()` 快照字典（兼容缺少新字段的旧版 `karaokemad.project.v1` 清单）。绝不原地修改，也绝不更新 `ProjectContext`。
  - `base_dir`: 工程根目录（用于解析相对路径；可为 `str | Path | None`）。
- **`inspect_manifest(manifest, base_dir)` 返回格式**：
  JSON 可序列化列表，每项包含：
  - `key`: 清单字段路径键，如 `"source_audio"`、`"instrumental_audio"`、`"chorus_audio"`、`"timed_lrc"`、`"nicokara_project"`、`"mad_project_file"`、`"mad_videos.0"`、`"exports.karaoke_on"`。
  - `path`: 解析后的完整规范路径字符串（未配置为 `""`）。
  - `status`: `"ok"` | `"missing"` | `"empty"` | `"unset"` | `"inaccessible"`。
  - `size_bytes`: `int | None`（空文件为 `0`，缺失/未配置为 `None`）。
  - `optional`: `bool`（`source_audio` 与 `lyrics_file` 为 `False`，其余可选音轨、素材与成品为 `True`）。
  - 另附只读展示元信息 `label`、`category`、`raw_path`。
- **弹窗输出**：
  - 接受（`Accepted`）时 `dialog.relinks` 为有变化的重连字典（JSON 可序列化）：
    ```json
    {
      "source_audio": "D:\\Song\\audio\\song.flac",
      "exports.karaoke_on": "D:\\Song\\exports\\OnVocal.mp4",
      "mad_videos.0": "D:\\Song\\video\\bg.mkv"
    }
    ```
  - 取消或关闭时 `dialog.relinks` 恒为 `{}`。

### 1.2 公开方法与辅助函数

| 接口 | 说明 |
| :--- | :--- |
| `resolve_manifest_path(raw_path, base_dir) -> str` | 基于 `base_dir` 解析相对路径并规范化。 |
| `probe_single_file(resolved_path) -> tuple[str, int \| None]` | 单路径探测（不遍历目录），区分 `ok`、`missing`、`empty`、`unset`、`inaccessible`（含 `PermissionError` 可读校验）。 |
| `validate_relink_candidate(category, candidate_path)` | 校验替代文件存在性、可读性、非空与类别扩展名匹配。 |
| `dialog.rescan()` / `dialog.wait_for_scan(timeout=5.0)` | 重新发起后台异步探测 / 等待后台扫描完成并刷新信号。 |
| `dialog.stage_relink(key, candidate_path) -> tuple[bool, str]` | 为缺失/异常项暂存替代文件；严格禁止替换 `export_dir`、`mad_work_dir` 与类别不匹配/空文件。 |
| `dialog.revert_relink(key)` / `revert_current_relink()` / `clear_all_relinks()` | 撤回单项或全部重连暂存。 |
| `dialog.set_filter(mode)` / `set_collapse_duplicates(bool)` / `set_search_text(text)` | 状态筛选（`all`/`issues`/`ok`/`unset`/`relinked`）、折叠重复路径与关键词搜索。 |
| `dialog.copy_current_path() -> str` | 复制当前路径到系统剪贴板。 |
| `dialog.collect_relinks() -> dict[str, str]` | 返回当前有变化的重连字典副本。 |

---

## 2. 核心设计要点

1. **零磁盘遍历与非阻塞异步扫描**：仅检查传入 `manifest` 内登记的文件路径，不扫描整个磁盘；弹窗通过后台守护线程 `_AsyncManifestScanner` 探测并按规范路径去重缓存，慢盘或卡住的网络共享路径不会冻结 UI，随时关闭弹窗时断开信号并安全丢弃迟到结果。
2. **多处引用与折叠重复**：跨字段按 Windows 大小写与斜杠无关规范路径识别同一文件多处引用（如 `mad_videos.0` 与 `exports.mad_video`），列表显示「多处引用 ×N」，支持通过平滑胶囊开关一键「折叠重复路径」。
3. **严格只读安全护栏**：`export_dir` 与 `mad_work_dir` 仅作只读信息展示，禁止替换输出目录；不移动、清理或覆盖任何磁盘文件；不在弹窗内修改或保存 `ProjectContext`。

---

## 3. 建议接入示例（供 Astra 参考）

> 以下为建议接线代码，当前尚未写入主工作站第一或第七步页面。

```python
from PySide6 import QtWidgets
from qt_ui.project_health import ProjectHealthDialog

dlg = ProjectHealthDialog(ctx.to_dict(), ctx.project_dir, parent=self)
if dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted) and dlg.relinks:
    updates = {}
    mad_videos = list(ctx.mad_videos)
    exports = dict(ctx.exports)
    for key, new_path in dlg.relinks.items():
        if key.startswith("exports."):
            exports[key.split(".", 1)[1]] = new_path
            updates["exports"] = exports
        elif key.startswith("mad_videos."):
            idx = int(key.split(".", 1)[1])
            if 0 <= idx < len(mad_videos):
                mad_videos[idx] = new_path
                updates["mad_videos"] = mad_videos
        else:
            updates[key] = new_path
    if updates:
        ctx.update(**updates)
```

需要 Astra 对接确认的事项：
- `mad_videos.<idx>` 键为 0 起始下标字符串（如 `"mad_videos.0"`），`exports.<name>` 为点分键（如 `"exports.karaoke_on"`），标量字段直接使用 `ProjectContext.to_dict()` 顶层键名。
- 建议在第一步「打开旧工程」后与第七步「开始交付」前提供「健康检查」入口，调用 `inspect_manifest(ctx.to_dict(), ctx.project_dir)` 统计异常数徽章。

---

## 4. 测试结果与截图验证方法

### 4.1 自动化单元测试

```powershell
.\runtime\python.exe -X utf8 -m unittest test_project_health -v
```

结果：**5 / 5 项全部通过（OK）**。

| 用例 | 覆盖范围 | 结果 |
| :--- | :--- | :--- |
| `test_legacy_manifest_relative_paths_empty_and_optional_tracks` | 旧版清单兼容、相对路径解析、0 字节空文件、未配置可选音轨、必需/可选标识与原清单不变 | PASS |
| `test_inaccessible_permission_error_and_directory_handling` | `PermissionError` 识别为 `inaccessible`（含 Windows 读权限拒绝模拟）、目录路径不误报为空文件 | PASS |
| `test_duplicate_references_and_folding` | 大小写/斜杠/相对路径多处引用识别、折叠重复路径、剪贴板路径复制与原清单不变 | PASS |
| `test_relink_validation_accept_cancel_and_forbidden_dirs` | 缺失项重连校验（类别不匹配/空文件/缺失拦截）、禁止替换 `export_dir`/`mad_work_dir`、`relinks` 契约、取消返回 `{}` | PASS |
| `test_slow_network_path_non_blocking_close_and_large_list_lifecycle` | 模拟阻塞网络路径 + 1,650 项长列表不卡主线程、扫描中途关闭无阻塞无崩溃、销毁后切深浅主题零 `RuntimeError` | PASS |

### 4.2 独立演示与 125% 缩放截图验证

- 独立交互演示（使用临时目录合成相对路径、空文件、缺失文件与重复引用）：
  ```powershell
  .\runtime\python.exe -X utf8 qt_ui/project_health.py
  ```
- 已通过离屏 `QT_SCALE_FACTOR=1.25` 渲染验证（`1220×740`，`dpr=1.25`）。

---

## 5. 未完成项（需主界面集成阶段完成）

- 主工作站第一、七步入口接线以及接收 `dialog.relinks` 后写回 `ProjectContext.update(...)` 并刷新界面（Astra 负责）。
