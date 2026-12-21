# 角色参考图与排除图管理（ReferenceGalleryDialog）交接文档

> **当前状态**：已完成**单独验证**（尚未接入 `qt_ui/mad_materials.py`，主界面连接由 Astra 负责）。本任务仅编写以下 3 个文件，未改动 `qt_ui/mad_materials.py`、`mad/`、主界面或主题，也不加载或下载任何视觉模型：
>
> - 组件实现：[qt_ui/reference_gallery.py](../qt_ui/reference_gallery.py)
> - 自动化测试：[test_reference_gallery.py](../test_reference_gallery.py)
> - 本交接文档：[docs/REFERENCE_GALLERY_HANDOFF.md](REFERENCE_GALLERY_HANDOFF.md)

---

## 1. 公共接口与数据契约

### 1.1 类签名与返回值

```python
from qt_ui.reference_gallery import ReferenceGalleryDialog

dialog = ReferenceGalleryDialog(references, avoid_references, character="", parent=None)
```

- **输入（严格只读）**：
  - `references`: 主角参考图本地路径字符串列表（可为空或 `None`）。
  - `avoid_references`: 易混淆角色排除图本地路径字符串列表（可为空或 `None`）。
  - `character`: 初始角色名字符串（默认 `""`）。
- **输出（JSON 可序列化）**：
  - 接受（`Accepted`）时 `dialog.result_data` 为：
    ```json
    {
      "character": "空门苍",
      "references": ["D:\\Refs\\空門蒼 [01].png"],
      "avoid_references": []
    }
    ```
  - 取消或关闭时 `dialog.result_data` 为 `None`。
  - 全空状态允许直接确认以清除参考图配置；存在本地校验错误时确认按钮拦截提交并在顶部清晰列出错误项。

### 1.2 公开方法与辅助函数

| 接口 | 说明 |
| :--- | :--- |
| `normalize_full_path(path_str) -> str` / `canonical_path_key(path_str) -> str` | 处理 Windows 大小写与斜杠差异、保留目录区分（同名不同目录绝不误判）、安全支持方括号 `[01]` 与中日文路径。 |
| `load_image_with_exif(path_str) -> tuple[QImage \| None, str]` | 通过内存 `QBuffer` + `QImageReader.setAutoTransform(True)` 读取图片并立即关闭 OS 文件句柄（避免 Windows 文件占用锁），严格按 EXIF 方向旋转。 |
| `probe_image_thumbnail(path_str)` | 本地校验存在性与可解码性并返回 `(status, error_msg, (w, h), thumb_qimage)`。 |
| `dialog.validate() -> list[dict]` | 执行本地校验，返回错误列表，错误码含 `missing`、`corrupt`、`cross_column`、`avoid_without_references`。 |
| `dialog.add_paths(column, paths) -> dict` | 向 `"references"` 或 `"avoid_references"` 保留顺序追加路径，自动同栏去重、阻止新增引入跨栏冲突。 |
| `dialog.remove_indices(column, indices) -> int` | 仅从本次列表移除选中项，绝不删除磁盘文件。 |
| `dialog.move_indices(from_column, indices) -> int` | 保留相对顺序跨栏移动。 |
| `dialog.clear_all()` | 清空本次两栏列表（绝不删除磁盘文件）。 |
| `dialog.open_zoom_for(column, row) -> bool` | 打开按 EXIF 方向显示的轻量放大查看灯箱（支持适应窗口 / 100% / 放大 / 缩小）。 |
| `dialog.reference_paths()` / `dialog.avoid_paths()` | 获取两栏当前完整路径列表副本。 |

---

## 2. 核心设计要点

1. **双栏直观管理**：左侧「主角参考图（正向）」，右侧「易混淆角色（排除图）」，两栏均支持文件拖放（含空态拖放区）、多选批量添加、列表移除（`Delete` 键）、跨栏移动与双击放大查看。
2. **严格本地校验、不碰 AI 模型**：仅做本地路径存在性、图像解码完整性、跨两栏重复与「排除图不可单独存在」校验；页面明确提示单人参考图要求以及人脸模型检测仍由后端负责。
3. **非阻塞与安全关闭**：64 张以内即时校验零竞态，大批量（如 1,650+ 项）自动切换至单后台线程 `_AsyncImageProber` 异步加载缩略图；关闭窗口时立即递增代数、断开信号并 `join` 线程，防止回写已销毁对象。

---

## 3. 建议接入示例（供 Astra 参考）

> 以下为建议接线代码，当前尚未修改 `qt_ui/mad_materials.py`。

```python
from PySide6 import QtWidgets
from qt_ui.reference_gallery import ReferenceGalleryDialog

dlg = ReferenceGalleryDialog(
    list(self.refs),
    list(self.avoid),
    character=self.character.text().strip(),
    parent=self,
)
if dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted) and dlg.result_data is not None:
    self.character.setText(dlg.result_data["character"])
    self.refs = list(dlg.result_data["references"])
    self.avoid = list(dlg.result_data["avoid_references"])
    if self.refs:
        self.vision.setChecked(True)
    elif not self.refs and not self.avoid:
        self.strict.setChecked(False)
    self.show_refs()
```

需要 Astra 对接确认的事项：
- `MaterialDialog` 可将原有「参考图 / 排除图 / 清空」三按钮合并为一个「管理参考图…」入口（或保留简短计数显示），点击即打开 `ReferenceGalleryDialog`。

---

## 4. 测试结果与截图验证方法

### 4.1 自动化单元测试

```powershell
.\runtime\python.exe -X utf8 -m unittest test_reference_gallery -v
```

结果：**6 / 6 项全部通过（OK）**。

| 用例 | 覆盖范围 | 结果 |
| :--- | :--- | :--- |
| `test_empty_lists_allowed_to_clear_and_avoid_alone_blocked` | 全空允许确认清除、排除图单独存在拦截确认、清空后允许确认 | PASS |
| `test_duplicates_case_slash_brackets_japanese_and_same_name_diff_dirs` | Windows 大小写/斜杠去重、原序保留、方括号与日文路径、同名不同目录不误判、输入只读 | PASS |
| `test_exif_orientation_display` | EXIF Orientation=6 (`60×30`) 正确旋转为 `30×60` 显示与缩略图 | PASS |
| `test_corrupt_missing_and_cross_column_validation` | 损坏图片、0 字节文件、路径缺失、跨两栏冲突（含大小写差异）全部拦截至修正通过 | PASS |
| `test_cross_column_move_cancel_and_source_file_integrity` | 跨栏双向移动、移除与清空后校验源文件存在且 SHA-256 完全不变、取消返回 `None` | PASS |
| `test_large_gallery_async_close_and_theme_lifecycle_safety` | 1,650 项大列表后台探测中随时关闭不崩溃、销毁后切深浅主题零 `RuntimeError` | PASS |

### 4.2 独立演示与 125% 缩放截图验证

- 独立交互演示（使用临时目录合成带方括号和日文路径的演示图片）：
  ```powershell
  .\runtime\python.exe -X utf8 qt_ui/reference_gallery.py
  ```
- 已通过离屏 `QT_SCALE_FACTOR=1.25` 渲染验证（`1180×720`，`dpr=1.25`）。

---

## 5. 未完成项（需主界面集成阶段完成）

- 与 `qt_ui/mad_materials.py` 原素材用途弹窗的入口连接及端到端初剪联调（Astra 负责）。
