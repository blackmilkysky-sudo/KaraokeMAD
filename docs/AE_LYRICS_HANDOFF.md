# AE 可编辑字幕图层导出（ae_lyrics）交接文档

> **当前状态**：已完成独立数据构造、ExtendScript (ES3) `.jsx` 生成、CLI 与自动化单元测试（6/6 通过）。**注意**：本工具导出的是可供 Adobe After Effects 手动运行的 `.jsx` 脚本，**并非**已验证的 `.aep` 工程，且本轮未启动真实 After Effects，所有真实 AE 渲染细节须由 Astra 后续在 AE 中实测验收。本任务仅新增以下 3 个文件：
>
> - 模块与 CLI：[ae_lyrics.py](../ae_lyrics.py)
> - 自动化测试：[test_ae_lyrics.py](../test_ae_lyrics.py)
> - 本交接文档：[docs/AE_LYRICS_HANDOFF.md](AE_LYRICS_HANDOFF.md)

---

## 1. 公共接口与命令行

### 1.1 Python API（数据构建与脚本生成分离）

```python
import ae_lyrics as ae

# 阶段 1：构造纯 JSON 可序列化的时间与比例进度模型
plan = ae.build_ae_timeline(
    lrc_text,
    fps=60.0,
    font="Meiryo",
    size=88,
    outline=4,
    before="#FFFFFF",
    after="#52CDFF",
    edge="#102445",
    fit=True,
    reading="both",          # none | kana | romaji | both
    singer_roles=None,       # 可选：Task B v1 声部分色配置
    comp_name="歌紡ぎ 字幕",
)

# 阶段 2：生成严格 ES3 兼容的 ExtendScript 源码
jsx_code = ae.render_ae_jsx(plan)

# 一步读取 LRC 并写入新 .jsx 文件（遇重名拒绝覆盖）
summary = ae.write_ae_jsx(lrc_path, output_jsx, fps=60.0, reading="both", singer_roles=None)
```

### 1.2 可复制命令行

```powershell
.\runtime\python.exe -X utf8 ae_lyrics.py --help
.\runtime\python.exe -X utf8 ae_lyrics.py "D:\本曲\打轴.lrc" "D:\本曲\字幕图层.jsx" --fps 60 --font "Meiryo" --size 88 --before "#FFFFFF" --after "#52CDFF" --reading both --singer-roles "D:\本曲\roles.json"
```

### 1.3 输出示例（标准输出 JSON）

```json
{
  "output": "D:\\本曲\\字幕图层.jsx",
  "format": "ae_extendscript_jsx",
  "verified_in_ae": false,
  "comp_name": "歌紡ぎ 字幕",
  "fps": 60.0,
  "duration": 5.0,
  "reading": "both",
  "line_count": 1,
  "warnings": []
}
```

---

## 2. 脚本结构与安全约定

- **零破坏性**：使用 `app.beginUndoGroup("歌紡ぎ 字幕图层")` / `try...finally { app.endUndoGroup(); }`，在当前工程中新建独立 `1920×1080` 透明字幕合成（`proj.items.addComp`），**绝不**清空、保存、关闭或渲染用户的 AE 工程。
- **可编辑双层 + 真实比例蒙版扫色**：
  - 每行生成 `Lxxx_Before`（未唱）与 `Lxxx_After`（已唱）两个原生可编辑 `TextLayer`；
  - `Lxxx_After` 基于 `layer.sourceRectAtTime(sampleTime, false)` 添加原生矩形蒙版 `KaraokeSweep`（`ADBE Mask Atom`），按真实字符前缀宽度与 `runs` 百分之一秒关键帧驱动右边界，空 `run` 停顿保持进度不跳变；
  - 可选生成汉字对齐的 `Lxxx_Kana_N` 与整行 `Lxxx_Romaji` 可编辑文字层。
- **ExtendScript (ES3) 安全**：全部非 ASCII 字符、引号、反斜杠与换行经 `es3_quote()` 转义为 ASCII `\uXXXX` / `\r`，不使用 `let`、`const` 或箭头函数。

---

## 3. 测试命令与结果

```powershell
.\runtime\python.exe -X utf8 -m unittest test_ae_lyrics -v
```

结果：**6 / 6 项通过（OK）**。

| 用例 | 覆盖内容 | 结果 |
| :--- | :--- | :--- |
| `test_inter_syllable_pause_holds_progress_and_line_end_time` | 音节间空 `run` 停顿保持进度不变、行尾保持 100% 至窗口结束 | PASS |
| `test_non_monospace_proportional_prefix_width_not_uniform` | 非等宽字符（`i` vs `W` vs `夢`）按真实前缀宽度分配进度，非均分 | PASS |
| `test_cross_fps_seconds_invariance` | `23.976` / `30` / `60` fps 关键帧秒数与进度完全一致 | PASS |
| `test_singer_roles_dual_ruby_duplicates_and_unsupported_reading` | 多人分色、双注音、同时间重复行保留、未实现模式明确报错 | PASS |
| `test_es3_escaping_special_chars_and_nondestructive_syntax` | 引号/反斜杠/换行/日文 ES3 转义、无 `let`/`const`/`=>`、无保存关闭渲染 | PASS |
| `test_write_ae_jsx_cli_and_overwrite_protection` | CLI `--help`、方括号日文路径、`--singer-roles` 实测、重名拒绝覆盖 | PASS |

---

## 4. 必须由 Astra 后续在真实 After Effects 中验收的项目

1. **字体名映射（PostScript Name）**：AE `TextDocument.font` 通常要求 PostScript 名称（如 `Meiryo` / `MeiryoUI` / `YuGothic-Medium`），需在真实 AE 中验证常见中日文字体是否命中或需 PostScript 名称映射表。
2. **矩形蒙版坐标系与 `sourceRectAtTime` 精度**：需在真实 AE 中核对居中文本图层（`CENTER_JUSTIFY`）的 `rect.left` / `rect.top` 与描边扩展 `pad` 是否完整覆盖首尾字符且扫色边缘无残影或偏移。
3. **关键帧插值类型**：确认默认线性关键帧在停顿区间无贝塞尔过冲（必要时可在 AE 脚本中显式设置 `KeyframeInterpolationType.LINEAR` / `HOLD`）。
4. **振假名（Kana）与罗马音纵坐标对齐**：核对 AE 基线坐标与 ASS `\an5` 中心坐标之间的垂直基线差，确认假名不压正文、罗马音不贴底边。
5. **跨帧率与撤销组体验**：分别在 23.976 / 60 fps 合成下运行脚本，确认单次 `Ctrl+Z` 可完整撤销整个字幕合成创建，且不污染用户原有合成。

## 5. 建议接入位置（供 Astra 参考）

- 第五步 `qt_ui/karaoke_studio.py` 增加「导出 AE 字幕脚本 (.jsx)」次级菜单项，复用当前 `Style` 与 `extras.singer_roles`。
