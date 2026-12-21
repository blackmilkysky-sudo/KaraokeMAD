# ASS 实际画面越界检查（subtitle_pixels）交接文档

> **当前状态**：已完成独立模块、CLI 与自动化单元测试（4/4 通过，均经本地 FFmpeg/libass 1920×1080 单帧实测），尚未接入主工作站第五步「检查整曲」（由 Astra 负责接线）。本任务仅新增以下 3 个文件：
>
> - 模块与 CLI：[subtitle_pixels.py](../subtitle_pixels.py)
> - 自动化测试：[test_subtitle_pixels.py](../test_subtitle_pixels.py)
> - 本交接文档：[docs/SUBTITLE_PIXELS_HANDOFF.md](SUBTITLE_PIXELS_HANDOFF.md)

---

## 1. 公共接口与命令行

### 1.1 Python API

```python
import subtitle_pixels as sp

report = sp.inspect_subtitles(
    ass_path,          # 工作站生成的 .ass 文件路径（只读，绝不修改）
    margin=96,         # 水平安全区边距（px，默认 96 即 90% 宽）
    margin_y=None,     # 可选垂直安全区边距（默认按 16:9 比例换算为 54px）
    max_samples=24,    # 默认采样时间点上限
    sheet=None,        # 可选：疑点画面拼图 PNG 新路径（无疑点不生成）
)
```

- 渲染策略：使用纯黑 (`0x000000`) + 纯白 (`0xFFFFFF`) 双底在单次 FFmpeg filtergraph 中渲染单帧，由 `alpha = 255 - (C_white - C_black)` 精确还原遮罩，同时捕获纯白文字与深色描边/阴影；绝不进行整曲视频编码。
- 自动分离 `body`（正文）、`kana`（上方假名）与 `romaji`（下方罗马音）实测像素范围，并对同时出现的正文行及注音层做像素交集碰撞检测。

### 1.2 可复制命令行

```powershell
.\runtime\python.exe -X utf8 subtitle_pixels.py --help
.\runtime\python.exe -X utf8 subtitle_pixels.py "D:\本曲\扫色.ass" --margin 96 --max-samples 24 --sheet "D:\本曲\sub_issues.png"
```

- 标准输出为 UTF-8 JSON，进度走 stderr，失败返回非零退出码；`--sheet` 与 `--output` 遇重名安全退出。

### 1.3 JSON 输出示例

```json
{
  "ass_path": "D:\\本曲\\扫色.ass",
  "canvas": {"width": 1920, "height": 1080},
  "safe_margin": {"x": 96, "y": 54},
  "total_dialogues": 42,
  "total_candidates": 30,
  "checked_count": 24,
  "uncovered_count": 6,
  "uncovered_reason": "候选时间点共 30 处，超过采样上限 max_samples=24，已优先覆盖首尾与最长句并均匀抽样，其余 6 处未抽检",
  "fonts": ["Meiryo"],
  "missing_fonts": [],
  "warnings": [],
  "finding_count": 1,
  "findings": [
    {
      "code": "edge_touch",
      "role": "body",
      "seconds": 2.0,
      "events": [0],
      "line_numbers": [15],
      "styles": ["Song"],
      "text": "EDGE_TOUCH_TEST",
      "bbox": {"left": 0, "top": 506, "right": 584, "bottom": 574, "width": 585, "height": 69, "pixels": 12450},
      "message": "body 实际像素已触及画面左边缘（画面外像素不可见，无法给出精确溢出量）",
      "suggestion": "请拆行、减小字号、启用超宽自动缩小或调整纵坐标后重新检查。"
    }
  ],
  "sheet": "D:\\本曲\\sub_issues.png"
}
```

---

## 2. 测试命令与结果

```powershell
.\runtime\python.exe -X utf8 -m unittest test_subtitle_pixels -v
```

结果：**4 / 4 项通过（OK）**。

| 用例 | 覆盖内容 | 结果 |
| :--- | :--- | :--- |
| `test_centered_normal_and_dual_ruby` | 居中正常双注音（含中文/日文/方括号路径），实测 `kana` 在 `body` 上、`romaji` 在 `body` 下且原 ASS 字节未变 | PASS |
| `test_edge_touch_safe_area_and_collision_with_sheet` | 故意贴边触发 `edge_touch`（且声明画面外不可测精确溢出）、双行重叠触发 `collision`、拼图写出与重名保护 | PASS |
| `test_long_line_autofit_vs_overflow` | `karaoke.Style(fit=True)` 长行自动缩小不触边 vs `fit=False` 触发超安全区/触边 | PASS |
| `test_blank_pause_invisible_glyph_missing_font_and_max_samples_cap` | 空白停顿不误报、出画非空字触发 `no_visible_glyph`、缺字体回退警告、`--max-samples` 覆盖统计与 CLI 端到端 | PASS |

---

## 3. 已知限制与尚未验证项

- 像素渲染依赖本机已安装字体与 bundled FFmpeg 的 libass；当存在 `missing_fonts` 时，libass 回退字体像素宽可能与目标交付环境不同（已在 `warnings` 明确提示）。
- 默认每行抽检中点与重叠区间中点，若存在极短动态动画标签（如 `\move` / `\t`）仅在事件端点触边，需调高 `--max-samples` 或结合主工作站 2 秒视频预览复查。

## 4. 建议接入位置（供 Astra 参考）

- `qt_ui/karaoke_studio.py` 第五步「检查整曲」中可作为可选「像素实测复核」按钮在后台线程运行，将 `findings` 与 `sheet` 关联至当前预览秒数定位。
