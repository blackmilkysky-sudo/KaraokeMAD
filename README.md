# 歌紡ぎ · Utatsumugi

## 首选下载 · 歌紡ぎ 0.95 Beta

**[Windows x64 完整离线版](https://github.com/blackmilkysky-sudo/KaraokeMAD/releases/download/v0.95.0-beta/KaraokeMAD-v0.95.0-beta-windows-x64.zip)** · [轻量编辑版](https://github.com/blackmilkysky-sudo/KaraokeMAD/releases/download/v0.95.0-beta/KaraokeMAD-v0.95.0-beta-windows-x64-editing-lite.zip) · [0.95 Beta 说明与校验文件](https://github.com/blackmilkysky-sudo/KaraokeMAD/releases/tag/v0.95.0-beta)

完整包适合首次使用，含离线分离、自动打轴和视觉模型。已经有手工轴／正式音轨、只剪辑和做字幕时，可选轻量编辑版；所缺模型可选装同版补充包，绝不会自动下载。0.95 Beta 是推荐试用版本，不是 1.0 正式版；旧版本保留在 [Releases](https://github.com/blackmilkysky-sudo/KaraokeMAD/releases)。

**歌紡ぎ（Utatsumugi）** 是一套面向 Windows x64 的本地化桌面工作站，**主要功能为服务于卡拉 OK（ニコカラ）视频的背景 MAD 剪辑**，同时完整覆盖日、中、英、韩多语种卡拉 OK 制作的七步流程：**工程管理 → 伴奏与和声分离 → 歌词与注音校对 → 逐字打轴 → 扫色字幕与样式 → MAD 背景剪辑 → 多版本成品交付与跨软件互通**。

软件基于 PySide6、Python 3.13 与 FFmpeg 构建，内置本地 ONNX 推理模型与变体假名字体，离线开箱即用，支持 GPU 加速（DirectML / CUDA，自动回退 CPU），并同步提供命令行与 AI Agent 自动化协作接口。

## 核心功能

### 1. MAD 背景自动初剪与时间线工作台（核心）
- **文件夹选材与图文混剪**：扫描素材文件夹内的横/竖屏视频、JPG 与 PNG 混剪，支持人工指定开场、结尾、主素材、穿插、指定时刻与跳过；初剪前支持「预估耗时与空间」，转码与分析过程中可随时安全停止并在续跑时复用已有缓存。
- **乐段节奏与运动匹配**：结合音频节拍、频谱通量能量与乐段疏密自动切镜并分配推镜，优先匹配画面运动量与同向运动衔接，并为后续歌词中的稀缺意象提前保留候选镜头。
- **离线视觉分析与角色选镜**：内置 CLIP ViT-B/32、DeepGHS 动漫人脸检测与 RapidOCR 文本检测，支持三帧多点复核、24 组常见意象标签、主角正向参考图与易混角色排除图、相似构图规避，以及按画面运动方向和景别检索镜头库。
- **AI Agent 导演模式与时间线精修**：内置监视器（单镜动效/双镜叠化预解码与多音轨混音预听），支持片段中心构图缩放与同源批量缩放、叠化/推拉/淡入淡出/闪白、锁镜换镜与一次撤销；支持「让 Agent 来剪辑」，可调用本机 Codex CLI 或复制文本任务交由其他 Agent 返回等长换镜方案，对照同一时间的起／中／末原帧与候选帧，再应用所选换镜；时间线、锁和素材变化后会阻止应用旧方案。
- **源帧与成片转场质检**：逐镜检查黑帧、画面突变、台标/场景文字、相似构图并生成疑点拼图与歌词画面拼图；支持对导出成片抽检切点闪烁、黑帧与重复帧。

### 2. 跨软件 NLE 互通与字幕自动合并
- **多剪辑软件工程导出**：支持导出 Premiere Pro（`.xml`）、After Effects（`.jsx`）、DaVinci Resolve（`.fcpxml`）、Adobe Audition（`.sesx`）与 CMX3600（`.edl`），并保留 `mad_project.json` 母版以便反复精修。
- **PR / AE 剪辑与字幕一键合并**：可导出 **合并版 AE 工程**（MAD 剪辑 + 可编辑字幕合成，同步渐变/双描边/投影/间奏提示点）与 **合并版 PR 工程**（含歌词标记的 FCP7 XML + SRT + 可选 V2 透明 Alpha 扫色字幕轨 `.mov`），并支持自动探测与直连启动本机已安装的剪辑软件。

### 3. 音轨提取、伴奏与和声分离
- **拖入视频即取音**：拖入单个视频自动提取 48 kHz 立体声 WAV 并加入 MAD 素材（多音轨视频支持前 12 秒试听选轨），自动同步至全站各步骤。
- **本地伴奏与留和声分离**：离线运行 `UVR-MDX-NET-Inst_HQ_3`、`UVR_MDXNET_KARA_2` 与可选去混响模型 `Reverb_HQ`，一键分离纯伴奏与人声、提取独立和声并防削波合成「留和声伴奏」，也支持直接导入已有官方伴奏；支持任务中途安全取消。
- **音轨对齐与漂移诊断**：基于互相关与 LUFS 检测不同母带的固定偏移和响度差，支持整曲多窗口漂移诊断及导出 Audition `.sesx` 精修。

### 4. 多语种歌词注音与逐字打轴
- **多语种注音与校对台**：支持自动 / 日语 / 韩语汉谚 / 中文 / 英语注音及双注音同屏（日语平假名 + 赫本罗马音、韩语汉谚混写与词义逐处确认 + 头音法则 + 现行罗马字 RR、中文拼音）；提供外来词原文上标、片假名/万叶假名风及内嵌 NINJAL 字库的 Unicode 变体假名等实验性字形工具。
- **听音核对与词典工具**：离线调用 `kaiwa-kana-ctc` 对比人声排查疑似误读，内置多源人名核对（日语维基 / Bangumi / 萌娘百科 / 百度百科）、LRCLIB 联网搜词、跨歌曲个人注音词典与行宽超限检查。
- **逐字打轴工作台**：支持日/中/英/韩离线自动打轴（英文可选按词或按音节），提供波形标尺、资源管理器式框选多选整体平移、摩尔均分/吸附起音、疑点导航、内存直出低延迟 PCM 播放（0.5×–1.25× 倍速与音量调节），并可桥接 SUG、Lin-K Lyrics、RhythmicaLyrics 等外部打轴工具。

### 5. 内置 NicoKara 扫色字幕与多版本交付
- **渐变双描边字幕引擎**：内置 6 组画刷与多色标渐变编辑器、声部分色、括号和声局部换色、自定义 `●` 间奏提示点 TTF 字库生成，提供连续帧流实时预览与「原曲 / Off Vocal / 和声」三轨热切换，并支持整曲原生像素质检。
- **多格式互通与样式复用**：完整支持 NicoKara Maker 3（`.n3proj`）双向读写（含无模板生成），以及 ASS / SRT / WebVTT / 简介时间戳导出和跨歌曲样式导入导出。
- **多版本成品交付与对账**：支持「一次画面编码、多版本复用」同时交付 **On Vocal / Off Vocal / 留和声**（MP4 / MKV；可选 NicoKara 渲染、ASS 烧录或直拷背景，以及 NVENC / QSV / AMF 硬件编码与 `libx264` 自动回退），内置重名保护、原子发布与交付后整曲解码音画对账，以及 Adobe 成片直拷视频、结合独立 PCM WAV／AIFF 的无损 MKV 交付。
- **批量建歌、单曲流水线与归档**：支持按目录批量建歌与可暂停/续跑的批量执行队列、只读预检、逐首审核与字幕版本保护、单曲自动化断点流水线、单曲工程便携 ZIP 归档/重连，以及便携环境与模型 SHA-256 自检。

## 快速开始

1. 从本页顶部的**首选下载**选择 Windows ZIP；GitHub 自动生成的 Source code 压缩包仅含源码。
2. 将 ZIP 完整解压到可写的短路径（例如 `D:\Apps\KaraokeMAD`），打开文件夹后**直接双击顶层的 `启动歌紡ぎ.cmd`** 即可启动。所有源码、Python 3.13 运行时、PySide6、FFmpeg 与本地模型均收纳在 `app/` 目录中，无需手动寻找或配置环境。
3. 拖入音频或单个视频，再打开歌词；已有音源时可选择保留配乐。自动打轴和 MAD 初剪完成后，请在时间轴上复核切点、读音和声部。

参阅 [使用说明](使用说明.md)、[MAD 选镜与质检](docs/MAD_VISION.md)、[文件夹选材与 Agent 导演](docs/MAD_FOLDER_AGENT.md) 和 [命令行工作流](docs/AGENT_WORKFLOW.md)。Adobe、DaVinci Resolve、NicoKara Maker 等第三方应用需另装。内置模型、字体与依赖的来源及开源许可详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 源码开发

将同版本便携包 `app` 目录中的 **runtime、vendor、audio_vendor、gpu_vendor、ui_vendor、models** 复制到仓库根目录，保留仓库内已有的源码和文档。PowerShell 下可运行以下命令：

~~~powershell
.\runtime\python.exe -B -X utf8 portable_check.py . --verify-hashes --fail-on-core
.\runtime\python.exe -B -X utf8 app.py --step lyrics
$env:QT_QPA_PLATFORM = 'offscreen'
.\runtime\python.exe -B -X utf8 -m unittest discover -s . -p 'test_*.py'
~~~

在已安装 Git 的完整工作目录中运行以下命令创建本地便携包。先用 `--check` 核对清单，然后选择未用过的版本号。脚本使用本地运行环境和模型，不下载依赖，不上传文件。可另加 `--lite` 同时生成轻量编辑包和对应的 ONNX 补充包；完整离线包仍为默认。

~~~powershell
.\runtime\python.exe -B -X utf8 tools\build_release.py --check
.\runtime\python.exe -B -X utf8 tools\build_release.py v2026.12.17
~~~

`dist` 里会同时生成 ZIP、`.zip.sha256` 与 `.manifest.json`。任一文件重名都会停止构建。用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 校验 ZIP，解压后按清单核对文件。清单记录 Git 基线、工作区修改标志、每个文件的实际字节数和哈希。工作区有未提交改动时，请连同 ZIP 保留清单，单独的提交号无法还原全部打包内容。

开发计划见 [ROADMAP](docs/ROADMAP.md)。个人工程、演示视频、渲染结果和缓存不随发布包分发。
