# 转场和闪帧验收（transition_qc）交接文档

> **当前状态**：已完成独立模块、CLI 与自动化单元测试（7/7 通过，含合成帧与本地 FFmpeg 60fps 真实解码验证），尚未接入主工作站第六/七步导出后校验流程（由 Astra 负责接线）。本任务仅新增以下 3 个文件：
>
> - 模块与 CLI：[transition_qc.py](../transition_qc.py)
> - 自动化测试：[test_transition_qc.py](../test_transition_qc.py)
> - 本交接文档：[docs/TRANSITION_QC_HANDOFF.md](TRANSITION_QC_HANDOFF.md)

---

## 1. 公共接口与命令行

### 1.1 Python API

```python
import transition_qc as tq

report = tq.inspect_transitions(
    project,          # mad_project.json 路径或只读字典
    video_path,       # 已存在的合成视频路径
    window=4,         # 每个切点前后各检查的输出帧数
    sheet=None,       # 可选：疑点前后帧并排拼图 PNG 路径（新文件；无疑点不生成）
)
```

其他辅助接口：
- `project_fps_fraction(project) -> Fraction`：解析工程精确分数帧率（默认 `24000/1001`）。
- `map_timeline_frame_to_output(timeline_frame, proj_fps, out_fps) -> tuple[float, int]`：按绝对时间直接映射输出帧号，消除跨片段累计取整漂移。
- `probe_video_info(video_path) -> dict`：利用内置 FFmpeg 获取输出帧率、时长与 `vfrdet` 可变帧率提示。
- `analyze_boundary_window(frames, start_frame, cut_frame, clip, prev_clip, out_fps) -> list[dict]`：单切点小窗口纯帧分析函数（便于离线合成验证）。

### 1.2 可复制命令行

```powershell
.\runtime\python.exe -X utf8 transition_qc.py --help
.\runtime\python.exe -X utf8 transition_qc.py "D:\工程\mad_project.json" "D:\工程\成片.mp4" --window 4 --sheet "D:\工程\transition_issues.png"
```

- 标准输出为 UTF-8 JSON，进度输出至 stderr，失败时退出码非零。
- `--sheet` 与 `--output` 仅允许写入新文件，遇重名直接报错退出；无疑点时不生成空图。

### 1.3 JSON 输出示例

```json
{
  "video": "D:\\工程\\成片.mp4",
  "project_fps": "24000/1001",
  "output_fps": "60/1",
  "output_fps_float": 60.0,
  "video_frames": 120,
  "expected_frames": 120,
  "vfr": false,
  "warnings": [],
  "checked_boundaries": 1,
  "finding_count": 1,
  "findings": [
    {
      "clip_id": "c002",
      "seconds": 1.0167,
      "output_frame": 61,
      "expected_cut_frame": 60,
      "effect": "cut",
      "category": "flashback",
      "basis": "切入下一镜后短暂回闪上一镜（F61，窗口序列 AAAABABBB）",
      "confidence": "high",
      "confidence_note": "典型的 A→B→A→B 漏帧回闪"
    }
  ],
  "sheet": "D:\\工程\\transition_issues.png"
}
```

---

## 2. 测试命令与结果

```powershell
.\runtime\python.exe -X utf8 -m unittest test_transition_qc -v
```

结果：**7 / 7 项通过（OK）**。

| 用例 | 覆盖内容 | 结果 |
| :--- | :--- | :--- |
| `test_fractional_fps_mapping_avoids_cumulative_drift` | `24000/1001 → 60` 跨 150 段绝对秒数映射，无逐段取整漂移 | PASS |
| `test_clean_hard_cut_A_to_B_zero_findings_and_no_empty_sheet` | 正常 `A→B` 硬切 0 疑点，且不写出空拼图 | PASS |
| `test_flashback_A_B_A_B_and_sheet_creation` | `A→B→A→B` 回闪检出、带帧号拼图写出与重名拒绝覆盖 | PASS |
| `test_single_black_frame_and_stray_frame` | 单黑帧与第三镜头异帧插入检出 | PASS |
| `test_expected_flash_white_dissolve_and_fade_not_falsely_flagged` | 预期 `flash` / `dissolve` 不误报，非 `flash` 白帧准确检出 | PASS |
| `test_short_tail_and_vfr_warning` | 短片尾截断检出与 VFR 视频显式告警 | PASS |
| `test_real_ffmpeg_decode_and_cli` | 本地 FFmpeg 生成 2 秒 60fps 测试 MP4（含中文/日文/方括号路径）实测解码与 CLI 端到端 | PASS |

---

## 3. 已知限制与尚未验证项

- 仅使用微型合成 60fps MP4 完成解码验证，**尚未**在真实整曲 23.976 → 60fps PR / AE / FFmpeg 导出成片上做批量复核。
- 若切点前后两镜头视觉极度相近（如连续同机位暗景），帧差低于阈值时可能漏报或降为低置信提示。
- 对于高 B-frame 复杂 GOP 或未转为 CFR 的 VFR 封装，二段 `-ss` 抽帧可能存在 ±1 帧偏移（已通过 `vfr` 警告提示）。

## 4. 建议接入位置（供 Astra 参考）

- `qt_ui/mad_quality.py` 或第七步交付完成后的可选「合成切点抽检」入口，以及 `mad/agent_cli.py` 扩展子命令（仅在已存在成片视频时运行）。
