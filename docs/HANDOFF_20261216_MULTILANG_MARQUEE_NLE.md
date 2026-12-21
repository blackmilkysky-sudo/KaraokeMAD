# 歌紡ぎ · 2026-12-16 交接文档（打轴框选多选、中英韩多语种与韩语汉谚注音/罗马字、PR/AE 自动合并、导出投稿页入口）

> **当前状态**：已完成本轮全部 5 项需求开发、离屏 Qt 视觉验收与全量单元测试，同步修正了 `docs/ROADMAP.md` 与 `docs/AUDIT_BACKLOG_20261215.md` 的状态滞后，并更新了根目录 `使用说明.md`。

---

## 一、本轮落地功能与改动清单

### 1. 文档滞后修复
- 修正 `docs/ROADMAP.md` 顶部七步总表第 7 步中滞后的「并补齐 NicoKara 模式声部签名过期提示与 1080p60 ROI 渲染提速」（实际已于 2026-12-16 前置落地），并同步更新总表第 3–7 步现状与 `docs/AUDIT_BACKLOG_20261215.md`。

### 2. 第 4 步逐字打轴：空白处框选多选 + 上方标尺/波形专属调时
- **涉及文件**：`qt_ui/timing_editor.py`
- **严格分区（时间调节仅限上方）**：
  - 定义 `SCRUB_BOTTOM = WAVE_TOP + WAVE_H + 4`（`112px`），并在画布上绘制分区细线。
  - **仅上方时间标尺与波形区域（`y <= SCRUB_BOTTOM`）** 允许点击/拖动调节播放头时间（`"scrub"`）。
  - **下方音节与空白区域（`y > SCRUB_BOTTOM`）** 点击或拖动空白处**绝不改变播放头时间**。
- **Windows 资源管理器式框选多选与批量精修**：
  - 从下方任意空白处按下并拖动即可拉出半透明蓝色框选矩形（`"marquee"`），实时选中与其相交的音节胶囊；点击空白处不拖动则清空多选。
  - 支持 `Ctrl+点击` / `Ctrl+框选` 反选、`Shift+点击` 连续范围选、`Ctrl+A` 全选本句、`Esc` 取消多选。
  - 选中多个音节后：
    - 拖动任一已选胶囊可**刚性整体平移**全部选中音节（`Shift+拖动` 连锁顺移，自动防与未选相邻音节重叠，单次拖动仅记 1 步撤销，撤回/重做同步恢复多选集合）。
    - 底部微调条自动切换显示 `已选 N 个音节（起时 – 止时）`，微调按钮标签动态切换为 `整体 -20ms / 整体 +20ms / 末尾 -20ms / 末尾 +20ms`；键盘 `←/→`（±20ms）与 `Shift+←/→`（±50ms）同步支持多选整体微调。
    - `摩尔均分` 与 `吸附起音` 在多选时自动作用于**所选音节范围**，单选/未选时保持整句行为。

### 3. 中 / 英 / 韩多语种自动对齐 + 韩语汉谚混写、汉字上方谚文标注与韩语罗马字
- **新增核心模块**：
  - **`korean_lang.py`**：零外部依赖纯离线韩语引擎。
    - 内置 ~1,800+ 常用教育用/歌词韩语汉字读音表（含繁/简/新字体变体）、常用汉谚复合词表与标准 **头音法则（두음법칙）** 及 `不(부/불)` 规则，支持将 `愛情을 맹세해`、`歷史와 理由`、`花樣年華` 等汉谚混写中的汉字自动转为标准谚文标注。
    - 实现标准韩国国立国语院 **现行罗马字标写法（Revised Romanization, RR）**，内置完整音韵同化规则：连音（연음，`사랑을→sarangeul`、`음악→eumak`）、双收音拆分与代表音（겹받침）、腭化（구개음화，`같이→gachi`）、鼻音化（비음화，`국민→gungmin`、`입니다→imnida`）、流音化（유음화，`신라→silla`）与送气化（거센소리되기，`좋다→jota`）。
    - 提供韩语谚文 → 跨语种 CTC 声学近似假名映射 `hangul_to_ctc_morae`。
  - **`multilang_align.py`**：离线多语种自动检测（`auto / ja / zh / en / ko`）、内置 ~1,400+ 常用汉字离线拼音表与中文拼音转写、英文按词/按音节切分（`en_unit="word" | "syllable"`）及英文 G2P 声学映射、50fps STFT 频谱通量起音与人声活跃包络（VAD）提取、基于内置 `kaiwa-kana-ctc` 帧级对数概率的**软音素族跨语种评分 + NumPy 向量化单调 Viterbi 强制对齐**（无 ONNX 模型时自动优雅降级至纯声学 VAD+起音 DP）。
- **全流程贯通（第 3 / 4 / 5 步）**：
  - `readings.py`、`dual_ruby.py`、`ass_ruby.py`：支持韩语汉谚混写 `@Ruby` 自动生成（`@Ruby1=愛情,애정`）、汉字上方谚文居中定位（与日语振假名一致，且支持汉谚混合词锚点对齐）、下方韩语现行罗马字、中文拼音与英文原样保留，同时 100% 兼容既有日语纯汉字歌词（如 `青空 / 夢見鳥`）测试契约。
  - `nico_renderer.py`：引入基于 `fontTools` TrueType `cmap` 的真实字形覆盖检测，离屏渲染遇到主字体缺失的韩语谚文（如 `을/맹/세/해/애/정`）或简体汉字（如 `这/里/的/爱/梦`）时自动注册并回退至 Windows 原生 `Malgun Gothic` / `Microsoft YaHei UI`，彻底杜绝离屏视频渲染豆腐块（已通过 1280×720 韩语汉谚混写与简体中文双样图视觉验收）。
  - 第 3 步（`qt_ui/pages.py`、`qt_ui/lyrics_extras.py`）：工具栏新增 `语种` 选择器（与工程 `ctx.extras["lyrics_lang"]` 跨页同步），个人注音词典与行内「存入词典」同时支持 `汉字=平假名` 与 `汉字=谚文`（如 `愛情=애정`）。
  - 第 4 步（`auto_timing.py`、`qt_ui/timing_editor.py`、`qt_ui/pages.py`）：顶栏新增 `自动打轴` + `语种` 下拉（`自动 / 日语 / 中文 / 英语 / 韩语`），工具菜单新增「英文按音节拆分对齐」切换；`TimingPage` 底部 `timing.auto_align` 转为 `_OptionalExtension`（隐藏空虚线占位并保持插件热挂载兼容）；CLI `auto_timing.py align` 新增 `--lang` 与 `--en-unit`。

### 4. PR / AE 剪辑工程与字幕图层自动合并
- **新增模块**：`nle_merge.py`（兼顾 Python API 与 `nle_merge.py ae|pr` CLI）+ `nico_renderer.py` 新增 `render_alpha_overlay_mov` / `render_alpha_overlay_subprocess` / `render-alpha` CLI（无损直通 Alpha `qtrle/argb` QuickTime `.mov`，原生兼容 PR / AE / 达芬奇）。
- **AE 自动合并（`export_merged_ae_jsx`）**：生成单一安全 ES3 脚本 `MAD_with_Subtitles_AE.jsx`（单撤销组、拒绝静默覆盖），同时构建 MAD 的 `CUT` + `MASTER 60fps` 合成与匹配分辨率/帧率/时长的可编辑扫色字幕子合成 `歌紡ぎ 字幕`（读取第 5 步样式与声部分色），并**自动将字幕子合成叠置为 `MASTER 60fps` 最顶层**；无 MAD JSON 时也支持直接基于单背景视频 + 音轨 + LRC 合并。
- **PR 自动合并（`export_merged_pr_bundle`）**：
  - 写出 `MAD_premiere_with_subtitles.xml`（V1 MAD 剪辑轨 + A1..An 对齐音轨 + 全部歌词行时间轴 `<marker>`；开启透明字幕轨选项时自动调用 `nico_renderer` 渲染 `MAD_subtitles_alpha.mov` 并挂载为 **V2 `<alphatype>straight</alphatype>` 透明字幕叠层轨**）。
  - 同步输出配套 `MAD_premiere_subtitles.srt`、合并版 `PR_with_Subtitles.jsx`（含 `PR_with_Subtitles_via_AE.jsx`）以及供 Adobe Dynamic Link 使用的 `MAD_with_Subtitles_AE.jsx`。
- **界面接入**：
  - 第 6 步（`qt_ui/mad_editor.py`）：「导出 ▾」菜单新增合并 AE（`.jsx`）、合并 PR（XML/SRT）与合并 PR（含透明字幕轨 `.mov`，后台线程渲染不阻塞 UI）。
  - 第 7 步（`qt_ui/pages.py` `ExportPage`）：新增「合并 PR/AE 字幕」按钮以及 `ToggleSwitch`「自动合并字幕 (PR / AE)」（默认开）与「附带透明字幕轨 (.mov)」（默认关）；「本地软件打开 ▾」优先打开已导出的合并版 PR XML / AE JSX。

### 5. 第 7 步导出区「打开投稿页」快捷入口（默认 B 站 + 自定义网址）
- **涉及文件**：`qt_ui/karaoke_studio.py`（`Delivery` 卡片）
- 新增 `打开投稿页` 与 `投稿网址 ▾` 两个轻量按钮（遵循 `UI_DESIGN_STANDARD.md` 极简规范与 `NoFocus` 策略）。
- 默认打开 B 站创作中心投稿后台（`https://member.bilibili.com/platform/upload/video/frame`）；菜单内置 B 站 / YouTube Studio / Niconico 投稿快捷预设，并支持「自定义投稿网址…」弹窗（含恢复 B 站默认、严格 `http/https` 协议校验，持久化于 `settings.json` 的 `upload_url` 字段，跨歌曲生效）。

---

## 二、验证结果

1. **新增专项单元测试**：`test_multilang_marquee_nle.py`（7 项全过：打轴分区与框选多选整体拖动/撤回、韩语汉字头音法则与现行罗马字、韩语汉谚 `@Ruby`/ASS/`NicoFrameCompositor` 渲染、个人词典韩语谚文校验、中/英/韩多语种自动对齐、AE 合并脚本与 PR 真 FFmpeg `qtrle` 透明 `.mov` V2 XML 合并、投稿网址校验/持久化/浏览器打开）。
2. **全量自动化单元测试**：
   ```powershell
   $env:QT_QPA_PLATFORM='offscreen'
   .\runtime\python.exe -X utf8 -m unittest discover -s . -p "test_*.py"
   ```
   结果：**全部通过**（含本次新增 7 项，总计 182 项）。
3. **视觉验收（离屏 Qt 渲染检查）**：
   - 1280×720 韩语汉谚混写（`愛情을 맹세해 運命의 밤`）渐变双描边 + 汉字上方谚文（`애정` / `운명`）+ 下方现行罗马字（`aejeongeul maengsehae unmyeongui bam`）零豆腐块。
   - 1280×720 简体中文（`这片星空里的爱与梦`）+ 拼音（`zhe pian xing kong li de ai yu meng`）零豆腐块。
   - 第 4 步框选多选画布与第 7 步深/浅双色毛玻璃主题排版无截断、无底色割裂。

---

## 三、常用新 CLI 命令速查

```powershell
$py = '.\runtime\python.exe'

# 1. 多语种自动逐字/逐词打轴（日 / 中 / 英 / 韩）
& $py -X utf8 auto_timing.py align "歌词.lrc" "vocals.wav" --lang auto --output "逐字初稿.lrc"
& $py -X utf8 auto_timing.py align "english.lrc" "vocals.wav" --lang en --en-unit syllable --output "en_syl.lrc"

# 2. 导出带透明通道的 QuickTime (.mov) 扫色字幕轨
& $py -X utf8 nico_renderer.py render-alpha "成品轴.lrc" "subtitles_alpha.mov" --config "nico_style.json" --width 1920 --height 1080 --fps 60

# 3. PR / AE 剪辑工程与字幕自动合并
& $py -X utf8 nle_merge.py ae "成品轴.lrc" "MAD_with_Subtitles_AE.jsx" --mad "mad_project.json" --reading both
& $py -X utf8 nle_merge.py pr "成品轴.lrc" "exports\pr_merged" --mad "mad_project.json" --reading both --render-alpha-mov
```
