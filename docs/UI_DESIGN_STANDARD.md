# 歌紡ぎ（Utatsumugi）UI 设计规范与组件标准 v1.1

> **适用范围**：本标准面向所有参与开发「歌紡ぎ（Utatsumugi）」界面的开发者与 AI 模型（GPT / Claude / Gemini / Codex）。后续新增任何步骤页面、扩展槽位（`ExtensionSlot`）或功能弹窗，**必须严格遵守本规范**，杜绝老旧方形原生控件、文字截断成省略号、样式割裂和过重动效。

---

## 1. 技术栈与轻量化红线

- **框架**：**PySide6-Essentials（Qt 6.12+，LGPL-3.0）**，独立安装于 `ui_vendor/`（通过 `runtime/python313._pth` 加载）。
- **严格精简原则**：
  - **禁止**引入 `PySide6-Addons`、`QtWebEngine`、`QtQuick/QML`、`Qt3D` 或重型第三方 UI 框架。
  - 所有组件仅基于 `QtCore`、`QtGui`、`QtWidgets` 与轻量 `QPainter` 抗锯齿自绘实现。
  - **零空闲 CPU 占用**：动画仅在交互/切换瞬间通过 `QPropertyAnimation` / `QVariantAnimation` 驱动，静止状态下禁止开启高频 `QTimer` 轮询重绘。
  - **线程安全**：任何音频分离、波形计算、网络查询或视频抽帧必须在后台 `threading.Thread` / `QThread` 中运行，严禁阻塞 Qt 主事件循环；跨线程回主线程更新 UI 统一使用 Qt Signal (`Signal`) 或 `QMetaObject.invokeMethod` / `QTimer.singleShot(0, ...)`。

---

## 2. 视觉美学：清透浅色毛玻璃（默认）+ 深邃夜蓝毛玻璃（一键切换）

### 2.1 背景、无边框一体标题栏与毛玻璃层（Windows 11 Mica / Win10 优雅降级）
- **禁止使用系统默认的白底原生 Win32 标题栏**（会与毛玻璃浅/深底色严重割裂）。主窗口及独立工具窗统一启用 `Qt.FramelessWindowHint` + `qt_ui/widgets.py:FramelessTitleBar`（38px 透明一体顶栏 + 极简 `─ / □ / ✕` 按钮 + Qt6 原生 `startSystemMove()` / 8 向 `startSystemResize()`，兼容 Win11 贴靠分屏）。
- Windows 11（Build ≥ 22621）自动启用原生 DWM **Mica / Acrylic 材质**（`DWMWA_SYSTEMBACKDROP_TYPE = 38`）+ 系统圆角窗口（`DWMWA_WINDOW_CORNER_PREFERENCE = 33`）+ 深浅色同步（`DWMWA_USE_IMMERSIVE_DARK_MODE = 20`），由 `qt_ui/theme.py:apply_windows_backdrop()` 统一注入。
- Windows 10 或未启用合成的环境下，自动降级为柔和的**雾白—冰蓝微渐变画布** + 半透明白卡片，保证视觉同样通透干净、不发黑不卡顿。

### 2.2 色彩 Token 表（统一引用 `qt_ui/theme.py:ThemeTokens`，禁止在业务代码中硬编码色值）

| Token | 浅色毛玻璃（默认 Light） | 深色毛玻璃（Dark） | 用途 |
| :--- | :--- | :--- | :--- |
| `bg_canvas_top` / `bg_canvas_bottom` | `#F4F8FD` → `#E8F1FC` | `#0D1523` → `#121E32` | 窗口底层柔和渐变画布 |
| `glass_rail` | `rgba(255, 255, 255, 0.72)` | `rgba(18, 28, 45, 0.78)` | 左侧导航栏半透明毛玻璃 |
| `glass_card` | `rgba(255, 255, 255, 0.84)` | `rgba(24, 36, 56, 0.84)` | 内容卡片主表面 |
| `glass_popup` | `rgba(255, 255, 255, 0.94)` | `rgba(22, 34, 54, 0.95)` | 二级浮层菜单 & Toast 提醒 |
| `surface_input` | `rgba(244, 248, 253, 0.92)` | `rgba(15, 24, 39, 0.88)` | 输入框 / 下拉框扁平底色 |
| `surface_hover` | `rgba(37, 116, 234, 0.08)` | `rgba(93, 168, 255, 0.14)` | 悬停淡蓝光晕 |
| `surface_active` | `rgba(37, 116, 234, 0.14)` | `rgba(93, 168, 255, 0.22)` | 选中项胶囊底色 |
| `border_glass` | `rgba(182, 204, 230, 0.65)` | `rgba(92, 128, 175, 0.36)` | 1px 通透玻璃描边 |
| `border_focus` | `#2574EA` | `#5DA8FF` | 焦点高亮边框 |
| `ink_primary` | `#0F243C` | `#EAF2FF` | 主文字 / 标题 |
| `ink_secondary` | `#3A5573` | `#A7BEDB` | 次级正文 |
| `ink_muted` | `#6B84A0` | `#728BA8` | 辅助说明 / 路径副行 |
| `accent` | `#2574EA` | `#4E9BFF` | 主强调冰蓝（主按钮/激活态） |
| `accent_hover` | `#1B62CC` | `#6BB0FF` | 主按钮悬停 |
| `ok` / `ok_bg` | `#127A52` / `rgba(18,122,82,0.11)` | `#4ADE80` / `rgba(74,222,128,0.14)` | 成功 / 就绪 |
| `warn` / `warn_bg` | `#B45A09` / `rgba(217,119,6,0.12)` | `#FBBF24` / `rgba(251,191,36,0.14)` | 警告 / 待核对 |
| `err` / `err_bg` | `#C82828` / `rgba(220,38,38,0.11)` | `#F87171` / `rgba(248,113,113,0.16)` | 报错 / 超宽 |

---

## 3. 扁平化、圆角与排版（彻底消除「上世纪方框」与「省略号看不清」）

### 3.1 禁止项与极简文案红线（硬规则）
1. **禁止使用原生方形 `QCheckBox`**：所有布尔开关一律使用 `qt_ui/widgets.py:ToggleSwitch`（胶囊滑动开关，带平滑位移与颜色过渡）。
2. **禁止使用带 3D 凸起/凹陷边框的控件**：全站采用纯扁平 1px 透明描边 + 柔和圆角。
3. **禁止大段常驻说明文字（抗视觉疲劳 / `!` 悬浮提示原则）**：
   - 页面、卡片、开关与工作台**只保留简短标题与动作标签**，禁止在页面上铺陈多行灰色副标题、操作教程段落或冗长提示。
   - 所有补充解释、快捷键指南、参数细节一律收敛进 **`InfoHint`（`18×18` 圆形 `!` 徽章）**，仅在鼠标悬停时弹出清晰说明。
   - `GlassCard(title, hint=...)`、`CollapsibleGlassCard(title, hint=...)`、`ToggleSwitch(checked, label, hint=...)`、`SlotPlaceholder` 与 `_scroll_page(parent, title, hint=...)` 均已原生内置 `!` 悬浮提示。
4. **主次分级与次要功能默认折叠**：
   - 每个步骤页仅将**最高频主任务**保持首屏展开（例如步骤 2 永远以 **Off Vocal / Inst 伴奏分离** 为第一张展开卡片）；
   - 进阶/可选的大模块（如步骤 2 的独立和声提取、波形对齐，步骤 1 的 Agent CLI 参考）**一律放入默认折叠的 `CollapsibleGlassCard(..., expanded=False)` 和/或右上角 `进阶功能 ▾` 二级毛玻璃菜单**，绝不喧宾夺主。
5. **禁止把长文字硬塞进定宽单行导致出现 `...` 省略号**：
   - 左侧使用 **`226px` 宽导航栏**（完整展示每步中文标题与就绪圆点），禁止在顶部横向硬挤 7 个步骤 + 长路径 + 一堆按钮。
   - **路径展示双行化**：所有文件路径通过 `PathField` 展示——第 1 行清晰显示**文件名**（加粗），第 2 行完整展示**所在目录**（自动换行或带清晰完整 tooltip），绝不允许把文件名截成看不清的省略号。
   - 动态状态反馈与错误详情（如 Toast）必须 `setWordWrap(True)` 且在闲置时隐藏。

### 3.2 圆角与间距体系
- **主内容卡片 (`GlassCard`)**：圆角 `14px`，内边距 `16px`，卡片间距 `12px`。
- **按钮 (`PillButton`) / 输入框 (`QLineEdit`) / 下拉框**：圆角 `10px`，最小高度 `34px`，水平内边距 `14px`。
- **状态胶囊 (`StatusBadge`) / 开关 (`ToggleSwitch`)**：全圆角胶囊（`radius = height / 2`）。
- **浮层二级菜单 (`FrostedMenu`) & Toast 提醒**：圆角 `14px`，柔和大投影（blur `24px`, `rgba(15, 36, 60, 0.14)`）。
- **字体层级**：
  - 页面主标题：`18pt` SemiBold（`Microsoft YaHei UI` / `Segoe UI`）
  - 卡片标题：`11.5pt` Bold
  - 正文与按钮：`9.5pt` Regular / Medium
  - 辅助说明与路径副行：`8.5pt` Regular（`ink_muted`）
  - 时间码与 CLI 命令：`9pt` 等宽（`Cascadia Mono` / `Consolas`）

---

## 4. 自然丰富的动效标准（克制、跟手、不拖沓）

所有动效统一使用 `QEasingCurve.OutCubic` 或 `QEasingCurve.OutQuart`（快速响应、柔和落位，禁止生硬线性动画或超过 `320ms` 的迟钝拖尾）：

| 交互场景 | 动效规格 | 对应组件 |
| :--- | :--- | :--- |
| **步骤页面切换** | `200ms` `OutCubic`：新页透明度 `0 → 1` + 轻位移 `14px → 0` | `AnimatedStack` |
| **胶囊开关切换** | `160ms` `OutCubic`：滑块圆珠平滑位移 + 轨道色平滑插值 | `ToggleSwitch` |
| **二级浮层菜单弹出** | `150ms` `OutCubic`：透明淡入 `0 → 1` + 纵向滑落 `8px → 0`；点击外部平滑关闭 | `FrostedMenu` |
| **全局 Toast 报错/状态提醒** | `220ms` `OutCubic` 从右上角滑入 + 淡入；底部细进度条倒计时；自动/手动点击平滑滑出；报错支持「展开详情」不截断 | `ToastManager` |
| **悬停与按压反馈** | 按钮与导航项柔和底色切换 + 焦点 1.5px 冰蓝描边 | 全局 QSS + `PillButton` |

---

## 5. 标准组件速查（供其他模型直接复用）

全部封装在 `qt_ui/widgets.py`，新增页面或填 `ExtensionSlot` 时直接 `from qt_ui.widgets import ...`：

1. **`InfoHint(tip, symbol="!", parent=None)`**：`18×18` 扁平圆角 `!` 悬浮提示图标，鼠标移入立即展示完整说明；全站所有长说明必须优先放入 `InfoHint`，保持画面清爽不累眼。
2. **`GlassCard(title="", subtitle="", badge=None, parent=None, *, hint="")`**：带圆角、半透明毛玻璃表面的主内容卡片；传入的 `hint`（或兼容的 `subtitle`）自动渲染为标题旁的 `!` 悬浮图标，内容加到 `card.body` 布局中。
3. **`CollapsibleGlassCard(title, hint="", badge=None, expanded=False, parent=None)`**：可折叠毛玻璃卡片，默认折叠（`expanded=False`），供次要/进阶大模块使用，点击顶栏或「展开 ▾ / 收起 ▴」切换，暴露 `is_expanded()` / `set_expanded(bool)` / `toggle()`。
4. **`ToggleSwitch(checked=False, label="", description="", parent=None, *, hint="")`**：扁平圆角滑动开关，带 `toggled(bool)` 信号；传入的 `hint`（或 `description`）自动渲染为行内 `!` 悬浮图标。
5. **`PillButton(text, variant="default"|"primary"|"soft"|"ghost"|"danger")`**：统一圆角扁平按钮。
6. **`PathField(label, placeholder, mode="open_file"|"open_files"|"open_dir"|"save_file", filters=...)`**：现代扁平路径选择器，文件名加粗显示、完整路径清晰可读、自带选择与清空按钮。
7. **`FrostedMenu(parent=None)`**：毛玻璃二级弹出菜单。底层采用独立 `_MenuActionRow(QFrame)` 布局自适应宽高（**严禁在 `QPushButton` 内嵌子布局**，否则会导致标题下缘和右侧长文字被截断！）。调用 `menu.add_action(title, callback, subtitle="", shortcut="", danger=False)` 与 `menu.add_separator()`，通过 `menu.popup_under(anchor_widget)` 或 `menu.popup_at(global_pos)` 带滑入动效弹出。
8. **`ToastManager`**（通过 `shell.toast(title, message="", tone="info"|"ok"|"warn"|"error", detail="", duration_ms=...)` 调用）：
   - **报错规范**：可恢复的校验错误、网络异常、导出失败**一律走 `shell.toast(..., tone="error", detail=...)`**（允许展开查看完整原因，不打断用户节奏）；仅在涉及不可逆数据丢失（如未保存退出确认）时使用模态确认对话框。
9. **`SlotPlaceholder(slot_id, title, description, ctx_keys, shell, context)`**：单行极简半透明虚线边框扩展槽（说明与上下文键收敛于 `!` 提示），支持 `shell.register_slot_widget(slot_id, factory)` 动态热挂载新 `QWidget`。

---

## 6. 扩展示例（其他模型照此编写即可完美融入）

```python
from qt_ui.widgets import CollapsibleGlassCard, GlassCard, InfoHint, PillButton, ToggleSwitch

def build_my_extension(parent, ctx, shell):
    # 主功能用 GlassCard，详细说明放进 hint（渲染为标题旁 '!' 悬浮图标）
    card = GlassCard("我的新模块", hint="自动继承清透浅色 / 深色毛玻璃主题，不铺陈冗长副标题", parent=parent)
    sw = ToggleSwitch(True, label="启用自动处理", hint="详细参数解释仅在鼠标浮上 '!' 时显示")
    card.body.addWidget(sw)

    # 进阶/低频选项用 CollapsibleGlassCard 默认折叠
    adv = CollapsibleGlassCard("进阶参数", hint="仅需微调时展开", expanded=False, parent=parent)
    card.body.addWidget(adv)

    btn = PillButton("开始执行", variant="primary")
    btn.clicked.connect(lambda: shell.toast("执行成功", "产物已写入单曲工程上下文。", tone="ok"))
    card.body.addWidget(btn)
    return card

# 挂载到任意预留槽位：
shell.register_slot_widget("timing.auto_align", build_my_extension)
```
