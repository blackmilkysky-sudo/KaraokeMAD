# 歌紡ぎ · 跨 Agent 操作速查

在 Codex、Antigravity 或 DeepSeek Harness 里打开 KaraokeMAD 根目录，指定需要处理的单曲目录。让 Agent 先读这份文档与 ROADMAP.md，再执行用户要求的步骤。界面和命令行可分别使用，命令行工具一般将结果写入指定文件，未必同步更新打开的 Qt 页面。

## 可直接复制的任务说明

> 阅读 docs/AGENT_WORKFLOW.md 和 docs/ROADMAP.md。检查我指定的单曲目录，识别音频、打轴歌词、@Ruby、背景和模板。已有人工成果优先复用。缺失的部分按需要补齐。输出放新目录，保留原文件。**每当完成注音初稿或自动打轴初稿时，必须先停下来汇报待核对项并强制询问我是否需要打开可视窗口手动核对（不要跳过询问直接导出 ASS 或成片）**。除非本次要求交付视频，否则停在字幕、工程和检查图。

## 强制人工核对门禁（Agent 必读红线）

当 Agent（DeepSeek / Codex / Antigravity 等）执行到 **注音** 或 **逐字打轴** 阶段，只要存在新增/自动生成的注音或时间轴（而非直接复用用户已核对的成品轴与 `@Ruby`），**必须严格执行双保险门禁**：

1. **禁止跳过人工确认直接往下跑**：
   - 执行完 `proof_cli.py`（或自动注音）后，若返回 `manual_review_required: true` 或存在待核对项（生僻人名、多音字、听音疑点），**必须先停止**，把待核对词条汇总给用户，并**明确询问用户是否要手动核对注音**。
   - 执行完 `auto_timing.py align`（或 `song_runner.py` 触发 `human_review` 暂停）后，**必须先停止**，汇报初稿总句数与待复核句数，并**明确询问用户是否要手动调轴**。
2. **用户确认核对时一键弹出可视 Qt 窗口（已预载当前歌曲音频与歌词）**：
   - 打开第 3 步「歌词与注音」一体化校对台（可直接点词改音 + 听音校对 + 联网查人名 + 随听音频）：
     ```powershell
     & $py -X utf8 qt_ui\shell.py --step lyrics --lyrics 'D:\本曲\歌词.lrc' --vocals 'D:\本曲\普通分离\vocals.wav'
     ```
     （若尚无人声分离文件，把 `--vocals` 换为 `--audio 'D:\本曲\原唱.flac'`；也可附加 `--project 'D:\本曲\utatsumugi.project.json'`。）
   - 打开第 4 步「逐字打轴」音节织带工作台（支持 `Alt+滚轮` 缩放、滚轮前后平移、播放不暂停 / 自动播放下一句跳过伴奏）：
     ```powershell
     & $py -X utf8 qt_ui\shell.py --step timing --timed-lrc 'D:\本曲\初稿.lrc' --vocals 'D:\本曲\普通分离\vocals.wav'
     ```
3. **继续条件**：仅在用户明确回复「已核对保存（并给出新路径或确认原路径）」或明确说「跳过手动核对，直接继续」后，才可进入第 5 步 `karaoke.py` 或执行 `song_runner.py resume <工作目录> --confirm-review`。

## 运行环境

从工作站根目录运行 PowerShell。将下方示例的路径换成本次输入。路径带方括号时，PowerShell 文件枚举使用 -LiteralPath。命令执行后检查 $LASTEXITCODE，失败时先处理错误。

~~~powershell
$py = '.\runtime\python.exe'
& $py -X utf8 -c "import json,workflow_state as w; print(json.dumps(w.detect_environment(),ensure_ascii=False))"
& $py -X utf8 timing_bridge.py status
~~~

完整复制工作站时保留 runtime、vendor、audio_vendor、ui_vendor、ui_assets、qt_ui、models、mad、docs 和根目录脚本。gpu_vendor 是 Windows x64、Python 3.13 的独立可选 DirectML 包。默认的 CPU 包留在 audio_vendor。若在新机器上无法加载 GPU 包，使用 --backend cpu，检查运行时识别的设备和权限。重新安装可选包时使用与便携环境匹配的 CPython 3.13 x64，在新的目标目录中执行 pip install --no-deps --only-binary=:all: --target .\gpu_vendor onnxruntime-directml==1.24.4。已经有包时无需重新安装。

## 处理顺序

1. 保留用户的时间轴和人工注音。检查原唱、Inst. 和留和声版来源，避免重复分离。歌曲目录里有多首曲目时先核对文件名、时长和音频对应关系。
2. 有官方伴奏时直接使用，普通分离和留和声分离按需选择。后一条命令已包含普通分离阶段，也可用 --vocals 复用已有 vocals.wav。两个命令使用独立输出目录。首次测试可选取短音频。

~~~powershell
& $py -X utf8 separate.py 'D:\本曲\原唱.flac' 'D:\本曲\普通分离' --backend auto
& $py -X utf8 backing_vocals.py 'D:\本曲\原唱.flac' 'D:\本曲\留和声分离' --backend directml --dereverb
~~~

3. 歌词缺失或存在生僻人名时按本次用户要求核对。`proof_cli.py` 默认列出待核对项，指定 `--name` 后才查询指定名字。没有时间轴才做初稿打轴。**`proof_cli.py` 与 `auto_timing.py align` 的输出 JSON 均带 `manual_review_required: true`、`next_action: "STOP_AND_ASK_USER"` 与现成的 `gui_command`——执行后必须先向用户汇报并强制询问是否手动核对，用户同意则直接运行 `gui_command` 拉起对应 Qt 窗口，切勿擅自跳过进入第 5 步！** 若通过 `song_runner.py run --auto-timing`（或 `--full-auto`）执行，默认也会停在 `human_review` 待确认态，待用户核对后以 `song_runner.py resume <工作目录> --confirm-review` 继续。

~~~powershell
& $py -X utf8 proof_cli.py 'D:\本曲\歌词.lrc'
& $py -X utf8 auto_timing.py align 'D:\本曲\歌词.lrc' 'D:\本曲\普通分离\vocals.wav' --output 'D:\本曲\初稿.lrc'
# 用户同意手动核对时，直接弹出预载好歌词与音频的 Qt 窗口：
& $py -X utf8 qt_ui\shell.py --step lyrics --lyrics 'D:\本曲\歌词.lrc' --vocals 'D:\本曲\普通分离\vocals.wav'
& $py -X utf8 qt_ui\shell.py --step timing --timed-lrc 'D:\本曲\初稿.lrc' --vocals 'D:\本曲\普通分离\vocals.wav'
~~~

4. 如果需要自动 MAD，按 [文件夹选材说明](MAD_FOLDER_AGENT.md) 运行 materials、review 和 autocut。需要主角与场景匹配时先读 [MAD_VISION.md](MAD_VISION.md)。用 shots 查看拼图，quality --frames --issue-sheet 检查源帧，review-plan 将人工标记导出为新方案。输出剪辑软件工程前用 inspect 检查轨道、素材和卡点。已有背景视频可以跳过这一步。
5. 第 5 步现已内置**原生 NicoKara 级多色标渐变 + 双描边渲染引擎**（`nico_renderer.py` + `n3_model.py`），并完全兼容 NicoKara Maker 3 `.n3proj` 双向导入与无模板/克隆导出（同时仍保留 `karaoke.py ass` 作为快速 ASS 选项）。
   - 查看或导入现有 `.n3proj` 样式 / 导出兼容 `.n3proj` / 导出高质量预览帧：
     ```powershell
     & $py -X utf8 nico_renderer.py import-n3 'D:\本曲\模板.n3proj' 'D:\本曲\nico_style.json'
     & $py -X utf8 nico_renderer.py preview-frame 'D:\本曲\成品轴.lrc' 'D:\本曲\preview.png' --seconds 12.5 --config 'D:\本曲\nico_style.json' --video 'D:\本曲\背景.mp4'
     & $py -X utf8 nico_renderer.py export-n3 'D:\本曲\成品轴.lrc' 'D:\本曲\输出工程.n3proj' --config 'D:\本曲\nico_style.json' --video 'D:\本曲\背景.mp4' --audio 'D:\本曲\原唱.flac'
     ```
   - 若用户需要快速 ASS，仍可使用 `karaoke.py ass`（详见 [字幕与成品命令行](ROADMAP.md#agent-命令行)）。
6. 需要成品时才调用 `delivery.py`：
   - **高质量 NicoKara 渐变双描边成片**（推荐）：传入 `--nico-config <样式.json 或 .n3proj> --nico-lrc <成品轴.lrc>`（可选 `--nico-roles <声部.json>`），画面仅渲染一次并复用于原唱/伴奏/留和声多版本。
   - **快速 ASS 成片**：传入 `--ass <字幕.ass>`。已烧字背景不要重复指定字幕参数。
   - 输出后核对视频与音轨末尾、各版本音源、帧率、长句和转场。最终把交付文件、未验证项目和实际使用的设备写进当次交接说明。
7. **本机外部剪辑 / 字幕软件调用（由用户显式选择，严禁静默拉起）**：
   - 运行 `& $py -X utf8 nle_launcher.py status`（或读取 `song_runner.py plan` 返回的 `local_nle_tools`）查看本机已安装的 Premiere Pro、After Effects、Adobe Audition、DaVinci Resolve、NicoKara Maker 3。
   - 导出 `.xml` / `.jsx` / `.sesx` / `.fcpxml` / `.n3proj` 后，若检测到对应本机软件已安装，**应主动向用户提供一个选项**，询问是否要直接用本机软件打开对应工程；仅在用户明确同意后才执行：
     ```powershell
     & $py -X utf8 nle_launcher.py launch pr --file 'D:\本曲\exports\premiere.xml'
     & $py -X utf8 nle_launcher.py launch ae --file 'D:\本曲\exports\AE.jsx'
     & $py -X utf8 nle_launcher.py launch au --file 'D:\本曲\exports\audition.sesx'
     & $py -X utf8 nle_launcher.py launch nicokara --file 'D:\本曲\输出工程.n3proj'
     ```
     或在 `song_runner.py run` 中由用户显式指定 `--open-in ae|pr|au|davinci|nicokara`。

上述命令已在本机便携运行时核对。其他 Agent 宿主还需分别验证 Windows 进程、文件访问与交互窗口能力。

