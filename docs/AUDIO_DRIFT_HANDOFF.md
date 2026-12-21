# 整曲音轨漂移诊断（audio_drift）交接文档

> **当前状态**：已完成独立模块、CLI 与自动化单元测试（5/5 通过，含 44.1 kHz vs 48 kHz 真实 FFmpeg 解码与合成漂移/插段/静音/重复节拍验证），尚未接入主工作站第二步波形对齐面板（由 Astra 负责接线）。本任务仅新增以下 3 个文件：
>
> - 模块与 CLI：[audio_drift.py](../audio_drift.py)
> - 自动化测试：[test_audio_drift.py](../test_audio_drift.py)
> - 本交接文档：[docs/AUDIO_DRIFT_HANDOFF.md](AUDIO_DRIFT_HANDOFF.md)

---

## 1. 公共接口与命令行

### 1.1 Python API

```python
import audio_drift as ad

report = ad.analyze_drift(
    reference,          # 参考音频路径（如原唱）
    target,             # 待检目标音频路径（如伴奏/和声）
    window_count=5,     # 分散窗口数（至少 3，默认 5）
    window_sec=None,    # 单窗口秒数（默认按重叠曲长自适应）
    max_offset_sec=10.0,# 每窗口最大搜索偏移秒数
    sample_rate=8000,   # 统一解码分析采样率
)
```

另提供纯数组入口 `analyze_drift_arrays(ref, target, sample_rate=8000, ...)`。

- **偏移正负方向（与 `mad/audio_tools.py` 及 `delivery.py` 完全一致）**：
  - `offset_ms > 0`：目标音轨偏早（需补前置静音 / `adelay`）；
  - `offset_ms < 0`：目标音轨偏晚或前奏更长（需裁去开头 / `atrim`）。
- **算法复杂度**：全程仅做一维局部窗口 FFT 归一化互相关（PCM + 正相关包络回退）与前缀和局部能量归一，**绝不**构造全长二维相关矩阵；只做只读诊断，绝不改动音频或写入 `sync`。

### 1.2 可复制命令行

```powershell
.\runtime\python.exe -X utf8 audio_drift.py --help
.\runtime\python.exe -X utf8 audio_drift.py "D:\本曲\原唱.flac" "D:\本曲\伴奏.wav" --windows 5 --max-offset 10.0
```

- 标准输出为 UTF-8 JSON，进度走 stderr，失败退出码非零；`--output` 遇重名安全退出。

### 1.3 JSON 输出示例

```json
{
  "reference": "D:\\本曲\\原唱.flac",
  "target": "D:\\本曲\\伴奏.wav",
  "sample_rate": 8000,
  "reference_duration_sec": 20.0,
  "target_duration_sec": 20.2,
  "sign_convention": "positive_ms=target_ahead_needs_adelay; negative_ms=target_delayed_needs_atrim",
  "classification": "gradual_drift",
  "reliable_windows": 5,
  "total_windows": 5,
  "median_offset_ms": -100.0,
  "drift_rate_ms_per_sec": -10.0,
  "estimated_cumulative_drift_ms": -200.0,
  "splice_jump_ms": null,
  "splice_between_sec": null,
  "windows": [
    {"start_sec": 1.2, "end_sec": 4.277, "center_sec": 2.738, "offset_ms": -27.4, "confidence": 0.94, "secondary_peak": 0.21, "method": "envelope_xcorr", "status": "ok", "reliable": true, "note": "局部匹配可靠"}
  ],
  "recommendation": "检出整曲逐渐漂移：斜率约 -10.000 ms/s，估计全曲累计偏差约 -200.0 ms。单一固定偏移在后半段会失步，请核对母带采样率/版本差异后再决定是否分段或做微速校正。"
}
```

---

## 2. 测试命令与结果

```powershell
.\runtime\python.exe -X utf8 -m unittest test_audio_drift -v
```

结果：**5 / 5 项通过（OK）**。

| 用例 | 覆盖内容 | 结果 |
| :--- | :--- | :--- |
| `test_fixed_advance_and_delay_sign_convention` | 人为提前（`+150ms`）与延后（`-220ms`）符号与 `audio_tools.py` / `delivery.py` 一致 | PASS |
| `test_gradual_drift_slight_stretch` | 1.01× 轻微拉伸准确识别为 `gradual_drift`，输出斜率与累计偏差 | PASS |
| `test_intro_difference_and_local_splice_insertion` | 前奏差异跳过首窗仍检出固定偏移；中段 400ms 插段准确识别为 `local_splice` | PASS |
| `test_silence_and_repetitive_beat_ambiguity_are_inconclusive` | 静音与重复节拍多峰跳过，返回 `inconclusive` 且不强推变速/对齐 | PASS |
| `test_different_sample_rates_real_ffmpeg_and_cli_readonly` | 44.1 kHz 与 48 kHz 真实 WAV（含方括号日文路径）经 FFmpeg 重采样、CLI 实测且原文件零改动 | PASS |

---

## 3. 已知限制与尚未验证项

- 本轮仅用合成波形与微型 7 秒双采样率 WAV 验证，**尚未**在真实不同母带（例如官方 CD vs 动画 TV-size / 现场 Live / 重混音）上进行大样本听检标定。
- 当整曲差异大于 `--max-offset`（默认 10 秒）时，需调大 `--max-offset` 再复测；高混响或完全不同编曲下会保守降为 `inconclusive`。

## 4. 建议接入位置（供 Astra 参考）

- 第二步「波形对齐」完成固定偏移后，可在折叠卡片中提供「整曲漂移诊断」按钮，调用 `analyze_drift()` 展示各窗口偏移与分类建议，提醒用户避免对 `gradual_drift` / `local_splice` 直接套用单一固定偏移。
