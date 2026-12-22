"""Qt controls for the native NicoKara-grade karaoke engine and multi-version delivery."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import hashlib
from pathlib import Path
import re
import threading
import time

from PySide6 import QtCore, QtGui, QtWidgets as W

import delivery
import hentaigana_font
import karaoke
import lyrics
import n3_model
import nico_renderer
import nle_launcher
from qt_ui.audio_player import SliceAuditionPlayer
from qt_ui.nico_studio import (
    NicoBrushEditor,
    NicoPreviewStage,
    ScrubSlider,
    make_brush_swatch_icon,
)
from qt_ui.widgets import FrostedMenu, GlassCard, InfoHint, PathField, PillButton, ToggleSwitch

MOVIES = '视频 (*.mp4 *.mov *.mkv *.m4v *.webm *.avi)'
ASS = 'ASS 字幕 (*.ass)'
N3PROJ = 'NicoKara 工程 (*.n3proj)'


def row(*items):
    box = W.QHBoxLayout()
    box.setSpacing(6)
    for item in items:
        if item is None:
            box.addStretch(1)
        else:
            box.addWidget(W.QLabel(item) if isinstance(item, str) else item)
    return box


def set_field(widget, path):
    if widget.path() != path:
        widget.set_path(path, emit=False)


def video_path(ctx):
    selection = ctx.get_extra('karaoke_video')
    auto = ctx.exports.get('mad_video', '')
    if isinstance(selection, dict) and selection.get('source') == auto:
        return selection['path']
    return auto


def update_video(ctx, value):
    ctx.set_extra('karaoke_video', {'path': value, 'source': ctx.exports.get('mad_video', '')})


def default_dir(ctx):
    import workflow_state as ws

    return ws.default_save_dir('export', ctx)


def _fmt_time(sec: float) -> str:
    s = max(0.0, float(sec))
    mins = int(s // 60)
    rem = s - mins * 60
    return f'{mins:02d}:{rem:05.2f}'


def _source_stamp(path):
    if not path:
        return None
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


class Studio(GlassCard):
    """Native NicoKara-grade Step 5 studio: 6-brush gradients, dual outlines, 60fps preview & .n3proj I/O."""

    ready = QtCore.Signal(object, object, str)
    _bg_frame_ready = QtCore.Signal(int, object)

    def __init__(self, ctx, shell):
        super().__init__(
            '扫色样式与预览',
            hint='支持 6 组画刷多色标渐变、双描边、振假名与罗马音、间奏 ● 提示点及实时预览，兼容 NicoKara Maker 3 (.n3proj) 双向读写。',
        )
        self.ctx, self.shell = ctx, shell
        self._syncing_ui = False
        self._nico_cfg = self._load_initial_config()
        self._compositor: nico_renderer.NicoFrameCompositor | None = None
        self._compositor_sig: tuple | None = None
        self._duration_sec: float = 10.0
        self._playing = False
        self._play_anchor_wall = 0.0
        self._play_anchor_t = 0.0
        self._bg_req_id = 0
        self._bg_source = None
        self._bg_canvas: tuple[int, int] | None = None
        self._bg_duration = 0.0
        self._bg_seek = QtCore.QTimer(self)
        self._bg_seek.setSingleShot(True)
        self._bg_seek.setInterval(70)
        self._bg_seek.timeout.connect(lambda: self._request_bg_frame(self.seconds.value()))
        self._last_bg_bucket: int | None = None
        self._audio_player = SliceAuditionPlayer()
        self._selected_audio_key: str = ''
        self._preloaded_audio: str = ''

        # Source media paths
        self.lrc = PathField('时间轴', '选择第 4 步的逐字歌词', 'open_file', '逐字歌词 (*.lrc *.txt)')
        self.lrc.changed.connect(self._on_lrc_field_changed)
        self.video = PathField('背景', '留空使用纯黑背景', 'open_file', MOVIES)
        self.video.changed.connect(self._on_video_changed)
        self.body.addWidget(self.lrc)
        self.body.addWidget(self.video)

        # Preset bar + custom preset CRUD + .n3proj import/open
        self.preset_combo = W.QComboBox()
        self.preset_combo.setMinimumWidth(190)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_selected)
        self.btn_preset_mgr = PillButton('管理 ▾', variant='ghost')
        self.btn_preset_mgr.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_preset_mgr.setToolTip('新建/复制、重命名或删除当前样式预设')
        self.btn_preset_mgr.clicked.connect(self._show_preset_menu)
        b_imp_n3 = PillButton('导入 .n3proj…', variant='soft')
        b_imp_n3.setToolTip('从已有 .n3proj 载入字体、渐变画刷、双描边与排版')
        b_imp_n3.clicked.connect(self.import_n3proj_dialog)
        b_open_n3 = PillButton('在 NicoKara 3 打开', variant='ghost')
        b_open_n3.setToolTip('用本机 NicoKara Maker 3 打开当前 .n3proj')
        b_open_n3.clicked.connect(self.open_in_nicokara)
        self.body.addLayout(row('样式预设', self.preset_combo, self.btn_preset_mgr, b_imp_n3, None, b_open_n3))

        # Main workspace split: Left = Live Stage + Transport; Right = Tabbed NicoKara Style Inspector
        panel = W.QHBoxLayout()
        panel.setSpacing(12)

        # Left column: Preview Stage + Scrub Bar + Transport
        stage_col = W.QVBoxLayout()
        stage_col.setSpacing(6)
        self.stage = NicoPreviewStage(self)
        self.stage.clicked.connect(self.toggle_play)
        # Keep self.canvas alias for backward compatibility
        self.canvas = self.stage
        stage_col.addWidget(self.stage)

        self.scrub = ScrubSlider(QtCore.Qt.Orientation.Horizontal, self)
        self.scrub.setRange(0, 1000)
        self.scrub.scrubbed.connect(self._on_scrub_ms)
        stage_col.addWidget(self.scrub)

        self.play = PillButton('▶ 预览', variant='primary')
        self.play.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.play.clicked.connect(self.toggle_play)
        self.sw_audio = ToggleSwitch(True, '带音乐')
        self.sw_audio.setToolTip('实时预览时同步播放下方选中的音乐轨（原曲 / Off Vocal / 和声）')
        self.sw_audio.toggled.connect(self._on_audio_toggle)
        self.time_lbl = W.QLabel('00:00.00 / 00:00.00')
        self.time_lbl.setProperty('role', 'mono')
        self.seconds = W.QDoubleSpinBox()
        self.seconds.setRange(0, 35999)
        self.seconds.setDecimals(2)
        self.seconds.setSuffix(' s')
        self.seconds.setSingleStep(0.1)
        self.seconds.valueChanged.connect(self._on_seconds_changed)
        stage_col.addLayout(row(self.play, self.sw_audio, self.time_lbl, None, self.seconds))

        # Audio track switcher row: 原曲 / Off Vocal / 和声 (unavailable = greyed out; none = small hint)
        self.audio_track_btns: dict[str, PillButton] = {}
        for tkey, tlabel in (('source', '原曲'), ('off', 'Off Vocal'), ('chorus', '和声')):
            btn = PillButton(tlabel, variant='default')
            btn.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _c=False, k=tkey: self.select_audio_track(k))
            self.audio_track_btns[tkey] = btn
        self.no_audio_hint = W.QLabel('未绑定音频（静音）')
        self.no_audio_hint.setToolTip('可在第 2 步分离音频或直接拖入窗口')
        self.no_audio_hint.setProperty('role', 'muted')
        self.no_audio_hint.setWordWrap(True)
        self.play_speed = W.QComboBox()
        self.play_speed.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.play_speed.setToolTip('预览倍速（支持 0.5× / 0.75× / 1.0× / 1.25×）')
        for sp_v in (0.5, 0.75, 1.0, 1.25):
            self.play_speed.addItem(f'{sp_v:g}×', sp_v)
        self.play_speed.setCurrentIndex(2)
        self.play_speed.currentIndexChanged.connect(self._on_speed_changed)
        self.vol_lbl = W.QLabel('🔊 100%')
        self.vol_lbl.setProperty('role', 'muted')
        self.vol_slider = W.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.vol_slider.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(100)
        self.vol_slider.setFixedWidth(72)
        self.vol_slider.setToolTip('调节字幕预览伴音音量')
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        stage_col.addLayout(
            row(
                '伴音',
                self.audio_track_btns['source'],
                self.audio_track_btns['off'],
                self.audio_track_btns['chorus'],
                self.no_audio_hint,
                None,
                self.play_speed,
                self.vol_lbl,
                self.vol_slider,
            )
        )

        self.lines = W.QComboBox()
        self.lines.setMinimumContentsLength(22)
        self.lines.setSizeAdjustPolicy(W.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.lines.activated.connect(self._on_line_activated)
        stage_col.addLayout(row('定位', self.lines))
        panel.addLayout(stage_col, 3)

        # Right column: Tabbed Style Inspector (Tab 1: Brushes & Gradients; Tab 2: Font, Dual Outline & Layout)
        self.inspector_tabs = W.QTabWidget(self)
        self.inspector_tabs.setMinimumWidth(330)

        # Tab 1: Brushes & Gradients
        tab_brush = W.QWidget()
        tab_brush.setObjectName('TabBrushBody')
        tab_brush.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, False)
        tab_brush.setAutoFillBackground(False)
        tab_brush.setStyleSheet('#TabBrushBody { background: transparent; }')
        tb_lay = W.QVBoxLayout(tab_brush)
        tb_lay.setContentsMargins(10, 10, 10, 10)
        tb_lay.setSpacing(8)
        self.brush_editor = NicoBrushEditor(tab_brush)
        self.brush_editor.changed.connect(self._on_brush_changed)
        tb_lay.addWidget(self.brush_editor)

        # Synced quick ASS fallback color buttons (keeps self.colors contract 100% intact)
        self.colors = {}
        for name, title in [('before', '未唱'), ('after', '已唱'), ('edge', '描边')]:
            button = PillButton(title, variant='soft')
            button.setToolTip('快速修改纯色（同步至 ASS 与当前纯色画刷）')
            button.clicked.connect(lambda _=False, key=name: self.choose(key))
            self.colors[name] = button
        quick_lbl = W.QLabel('快捷色：')
        quick_lbl.setProperty('role', 'muted')
        tb_lay.addLayout(row(quick_lbl, *self.colors.values(), None))
        tb_lay.addStretch(1)
        self.inspector_tabs.addTab(tab_brush, '画刷与渐变')

        # Tab 2: Main Font, Dual Outline & Layout
        tab_font = W.QWidget()
        tab_font.setObjectName('TabFontBody')
        tab_font.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, False)
        tab_font.setAutoFillBackground(False)
        tab_font.setStyleSheet('#TabFontBody { background: transparent; }')
        tf_lay = W.QVBoxLayout(tab_font)
        tf_lay.setContentsMargins(10, 10, 10, 10)
        tf_lay.setSpacing(7)

        self.font = W.QFontComboBox()
        self.font.setMaximumWidth(180)
        self.font.activated.connect(lambda _: self._on_font_changed('main_font', self.font.currentFont()))
        self.sw_bold = ToggleSwitch(True, '粗体')
        self.sw_bold.toggled.connect(lambda _c: self._on_style_control_changed())
        tf_lay.addLayout(row('正文字体', self.font, self.sw_bold, None))

        self.size = W.QSpinBox()
        self.size.setRange(24, 160)
        self.size.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.outline = W.QSpinBox()
        self.outline.setRange(0, 24)
        self.outline.valueChanged.connect(lambda _v: self._on_style_control_changed())
        tf_lay.addLayout(row('正文字号', self.size, '描边1', self.outline, None))

        self.sw_edge2 = ToggleSwitch(True, '第二描边')
        self.sw_edge2.toggled.connect(lambda _c: self._on_style_control_changed())
        self.edge2 = W.QSpinBox()
        self.edge2.setRange(0, 24)
        self.edge2.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.shadow_size = W.QSpinBox()
        self.shadow_size.setRange(0, 24)
        self.shadow_size.valueChanged.connect(lambda _v: self._on_style_control_changed())
        tf_lay.addLayout(row(self.sw_edge2, self.edge2, '阴影', self.shadow_size, None))

        self.preroll_spin = W.QDoubleSpinBox()
        self.preroll_spin.setRange(0.0, 5.0)
        self.preroll_spin.setSingleStep(0.1)
        self.preroll_spin.setSuffix(' s')
        self.preroll_spin.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.layout_mode = W.QComboBox()
        for code, label in n3_model.LAYOUT_MODES:
            self.layout_mode.addItem({'dual_stagger': '双行错落', 'dual_center': '双行居中'}.get(code, label), code)
        self.layout_mode.currentIndexChanged.connect(self._on_layout_changed)
        self.vertical_align = W.QComboBox()
        self.vertical_align.addItems(['顶部', '居中', '底部'])
        self.vertical_align.currentIndexChanged.connect(self._on_layout_changed)
        tf_lay.addLayout(row('排版', self.layout_mode, self.vertical_align, None))
        for spin in (self.size, self.outline, self.edge2, self.shadow_size):
            spin.setMaximumWidth(76)
        self.preroll_spin.setMaximumWidth(96)
        self.layout_mode.setMaximumWidth(165)
        reset_spacing = PillButton('恢复默认间距', variant='soft')
        reset_spacing.clicked.connect(self._reset_spacing)
        tf_lay.addLayout(row('提前显示', self.preroll_spin, None, reset_spacing))

        self._spacing_fields = {}
        spacing = W.QGridLayout()
        spacing.setHorizontalSpacing(6)
        for i, (name, label, lower, upper, hint) in enumerate((
            ('lyrics_interval', '正文字距', -10, 40, '负值收紧正文。导出 N3 时负值按 0 处理。'),
            ('line_space', '双行行距', 8, 260, '两行歌词之间的空白，单行模式下不生效。'),
            ('horizontal_margin', '左右边距', 10, 400, '控制可用宽度。居中短句保持在画面中央。'),
            ('vertical_margin', '上下边距', 10, 400, '距顶部或底部的留白，垂直居中时不生效。'),
        )):
            spin = W.QSpinBox()
            spin.setRange(lower, upper)
            spin.setSuffix(' px')
            spin.setMaximumWidth(90)
            spin.setKeyboardTracking(False)
            spin.setToolTip(hint + ' 按 1080p 设置，其他高度等比换算。')
            spin.setAccessibleName(label)
            spin.valueChanged.connect(self._on_layout_changed)
            self._spacing_fields[name] = spin
            setattr(self, name, spin)
            r, col = divmod(i, 2)
            spacing.addWidget(W.QLabel(label), r, col * 2)
            spacing.addWidget(spin, r, col * 2 + 1)
        tf_lay.addLayout(spacing)

        self.fit = ToggleSwitch(True, '超宽自动缩小')
        self.fit.toggled.connect(lambda _c: self._on_style_control_changed())
        self.sw_cue_dots = ToggleSwitch(True, '间奏 ● 提示点')
        self.sw_cue_dots.setToolTip('长间奏或前奏进入前自动绘制 3 颗倒数提示点（自动使用自定义 ● TTF）')
        self.sw_cue_dots.toggled.connect(lambda _c: self._on_style_control_changed())
        tf_lay.addLayout(row(self.fit, self.sw_cue_dots, None))
        tf_lay.addStretch(1)
        font_scroll = W.QScrollArea()
        font_scroll.setWidgetResizable(True)
        font_scroll.setFrameShape(W.QFrame.Shape.NoFrame)
        font_scroll.setWidget(tab_font)
        font_scroll.viewport().setAutoFillBackground(False)
        tab_font.setAutoFillBackground(False)
        self.inspector_tabs.addTab(font_scroll, '正文与排版')

        # Tab 3: Independent Furigana (Ruby) & Romaji Customization
        tab_reading_scroll = W.QScrollArea()
        tab_reading_scroll.setObjectName('ReadingTabScroll')
        tab_reading_scroll.setWidgetResizable(True)
        tab_reading_scroll.setFrameShape(W.QFrame.Shape.NoFrame)
        tab_reading_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        tab_reading_scroll.viewport().setAutoFillBackground(False)
        tab_reading_scroll.viewport().setObjectName('ReadingTabViewport')
        tab_reading_scroll.setStyleSheet(
            '#ReadingTabScroll, #ReadingTabViewport { background: transparent; border: none; }'
        )
        tab_reading = W.QWidget()
        tab_reading.setObjectName('TabReadingBody')
        tab_reading.setAutoFillBackground(False)
        tab_reading.setStyleSheet('#TabReadingBody { background: transparent; }')
        tr_lay = W.QVBoxLayout(tab_reading)
        tr_lay.setContentsMargins(10, 8, 10, 10)
        tr_lay.setSpacing(6)

        def _divider() -> W.QFrame:
            d = W.QFrame(tab_reading)
            d.setProperty('role', 'divider')
            return d

        self.reading = W.QComboBox()
        self.reading.addItems(['仅正文', '汉字振假名', '下方罗马音', '双注音'])
        self.reading.setToolTip('假名标在对应汉字或词组上方，罗马音居中位于整行下方')
        self.reading.currentIndexChanged.connect(lambda _i: self._on_style_control_changed())
        b_edit_ruby_words = PillButton('改读音 →', variant='ghost')
        b_edit_ruby_words.setToolTip('前往第 3 步「歌词与注音」单处或全文修改具体汉字假名读音')
        b_edit_ruby_words.clicked.connect(lambda: self.shell.go_to('lyrics') if hasattr(self.shell, 'go_to') else None)
        tr_lay.addLayout(row('显示模式', self.reading, None, b_edit_ruby_words))
        tr_lay.addWidget(_divider())

        # --- Furigana (Ruby) section ---
        ruby_hdr = W.QLabel('振假名')
        ruby_hdr.setProperty('role', 'section-title')
        tr_lay.addWidget(ruby_hdr)
        self.ruby_font_combo = W.QFontComboBox()
        self.ruby_font_combo.setMaximumWidth(175)
        self.ruby_font_combo.activated.connect(lambda _: self._on_font_changed('ruby_font', self.ruby_font_combo.currentFont()))
        self.sw_ruby_bold = ToggleSwitch(True, '粗体')
        self.sw_ruby_bold.toggled.connect(lambda _c: self._on_style_control_changed())
        tr_lay.addLayout(row('字体', self.ruby_font_combo, self.sw_ruby_bold, None))

        self.ruby_size = W.QSpinBox()
        self.ruby_size.setRange(12, 96)
        self.ruby_size.setMaximumWidth(64)
        self.ruby_size.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.ruby_edge1 = W.QSpinBox()
        self.ruby_edge1.setRange(0, 16)
        self.ruby_edge1.setMaximumWidth(56)
        self.ruby_edge1.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.ruby_gap = W.QSpinBox()
        self.ruby_gap.setRange(-12, 40)
        self.ruby_gap.setSuffix('px')
        self.ruby_gap.setMaximumWidth(68)
        self.ruby_gap.valueChanged.connect(lambda _v: self._on_style_control_changed())
        tr_lay.addLayout(row('字号', self.ruby_size, '描边', self.ruby_edge1, '间距', self.ruby_gap, None))

        self.sw_ruby_edge2 = ToggleSwitch(True, '二描边')
        self.sw_ruby_edge2.toggled.connect(lambda _c: self._on_style_control_changed())
        self.ruby_edge2 = W.QSpinBox()
        self.ruby_edge2.setRange(0, 16)
        self.ruby_edge2.setMaximumWidth(56)
        self.ruby_edge2.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.sw_ruby_sweep = ToggleSwitch(True, '随正文扫色')
        self.sw_ruby_sweep.toggled.connect(lambda _c: self._on_style_control_changed())
        tr_lay.addLayout(row(self.sw_ruby_edge2, self.ruby_edge2, self.sw_ruby_sweep, None))

        self.sw_ruby_custom_color = ToggleSwitch(False, '独立配色')
        self.sw_ruby_custom_color.toggled.connect(lambda _c: self._on_style_control_changed())
        self.ruby_color_btns: dict[str, PillButton] = {}
        for ck, clbl in (('before', '未唱'), ('after', '已唱'), ('edge', '描边')):
            cb = PillButton(clbl, variant='soft')
            cb.clicked.connect(lambda _=False, k=ck: self._choose_tier_color('ruby', k))
            self.ruby_color_btns[ck] = cb
        tr_lay.addLayout(row(self.sw_ruby_custom_color, *self.ruby_color_btns.values(), None))
        tr_lay.addWidget(_divider())

        # --- Romaji section ---
        rom_hdr = W.QLabel('罗马字')
        rom_hdr.setProperty('role', 'section-title')
        tr_lay.addWidget(rom_hdr)
        self.romaji_font_combo = W.QFontComboBox()
        self.romaji_font_combo.setMaximumWidth(128)
        self.romaji_font_combo.activated.connect(lambda _: self._on_font_changed('romaji_font', self.romaji_font_combo.currentFont()))
        self.sw_romaji_bold = ToggleSwitch(False, '粗体')
        self.sw_romaji_bold.toggled.connect(lambda _c: self._on_style_control_changed())
        self.romaji_case = W.QComboBox()
        self.romaji_case.addItem('小写', 'lower')
        self.romaji_case.addItem('首大写', 'title')
        self.romaji_case.addItem('全大写', 'upper')
        self.romaji_case.setMinimumWidth(96)
        self.romaji_case.setMaximumWidth(108)
        self.romaji_case.currentIndexChanged.connect(lambda _i: self._on_style_control_changed())
        tr_lay.addLayout(row('字体', self.romaji_font_combo, self.sw_romaji_bold, self.romaji_case, None))

        self.romaji_size = W.QSpinBox()
        self.romaji_size.setRange(12, 96)
        self.romaji_size.setMaximumWidth(64)
        self.romaji_size.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.romaji_edge1 = W.QSpinBox()
        self.romaji_edge1.setRange(0, 16)
        self.romaji_edge1.setMaximumWidth(56)
        self.romaji_edge1.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.romaji_gap = W.QSpinBox()
        self.romaji_gap.setRange(-12, 50)
        self.romaji_gap.setSuffix('px')
        self.romaji_gap.setMaximumWidth(68)
        self.romaji_gap.valueChanged.connect(lambda _v: self._on_style_control_changed())
        tr_lay.addLayout(row('字号', self.romaji_size, '描边', self.romaji_edge1, '间距', self.romaji_gap, None))

        self.sw_romaji_edge2 = ToggleSwitch(False, '二描边')
        self.sw_romaji_edge2.toggled.connect(lambda _c: self._on_style_control_changed())
        self.romaji_edge2 = W.QSpinBox()
        self.romaji_edge2.setRange(0, 16)
        self.romaji_edge2.setMaximumWidth(56)
        self.romaji_edge2.valueChanged.connect(lambda _v: self._on_style_control_changed())
        self.sw_romaji_sweep = ToggleSwitch(True, '随正文扫色')
        self.sw_romaji_sweep.toggled.connect(lambda _c: self._on_style_control_changed())
        tr_lay.addLayout(row(self.sw_romaji_edge2, self.romaji_edge2, self.sw_romaji_sweep, None))

        self.sw_romaji_custom_color = ToggleSwitch(False, '独立配色')
        self.sw_romaji_custom_color.toggled.connect(lambda _c: self._on_style_control_changed())
        self.romaji_color_btns: dict[str, PillButton] = {}
        for ck, clbl in (('before', '未唱'), ('after', '已唱'), ('edge', '描边')):
            cb = PillButton(clbl, variant='soft')
            cb.clicked.connect(lambda _=False, k=ck: self._choose_tier_color('romaji', k))
            self.romaji_color_btns[ck] = cb
        tr_lay.addLayout(row(self.sw_romaji_custom_color, *self.romaji_color_btns.values(), None))

        tr_lay.addStretch(1)
        tab_reading_scroll.setWidget(tab_reading)
        self.inspector_tabs.addTab(tab_reading_scroll, '振假名·罗马字')

        panel.addWidget(self.inspector_tabs, 2)
        self.body.addLayout(panel)

        # Primary export & inspection row
        save_n3 = PillButton('导出 .n3proj', variant='primary')
        save_n3.setToolTip('导出兼容 NicoKara Maker 3 的工程文件（有模板时保留原结构，无模板时直接生成）')
        save_n3.clicked.connect(lambda: self.save(True))
        save_ass = PillButton('导出 ASS', variant='soft')
        save_ass.clicked.connect(lambda: self.save(False))
        self.check = PillButton('检查整曲', variant='soft')
        self.check.setToolTip('用当前 Nico 样式检查缺字、越界、重叠与时间标记。背景留空时按 1920×1080 检查。\n'
                              '检查已导出的 ASS 请用「字幕工具 → 检查 ASS 实际画面」。')
        self.check.clicked.connect(lambda: self.start(check_only=True))
        self.roles_button = PillButton('声部分色', variant='soft')
        self.roles_button.clicked.connect(self.edit_roles)
        from qt_ui import workflow_tools
        self.more = PillButton('字幕工具 ▾', variant='soft')
        self.more.clicked.connect(lambda: workflow_tools.subtitle_menu(self, self.more))
        self.body.addLayout(row(save_n3, save_ass, self.check, self.roles_button, self.more, None))

        self.issues = W.QComboBox()
        self.issues.setSizeAdjustPolicy(W.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.issues.setMinimumContentsLength(18)
        self.issues.setSizePolicy(W.QSizePolicy.Policy.Expanding, W.QSizePolicy.Policy.Fixed)
        self.issues.activated.connect(self.jump_issue)
        self.issues.hide()
        self.body.addWidget(self.issues)

        self.save_state = W.QLabel('样式随工程保存，无需先导出 N3。旧 ASS 和 N3 需重新导出。')
        self.save_state.setWordWrap(True)
        self.body.addWidget(self.save_state)
        self.status = W.QLabel()
        self.status.setWordWrap(True)
        self.status.setProperty('role', 'muted')
        self.body.addWidget(self.status)

        # Timers & signals
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(33)  # ~30fps smooth preview playback
        self.timer.timeout.connect(self._on_play_tick)
        self._rebuild_timer = QtCore.QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.setInterval(90)
        self._rebuild_timer.timeout.connect(self._rebuild_compositor)
        self.ready.connect(self.finish)
        self._bg_frame_ready.connect(self._on_bg_frame_ready)

        self.cache_key = None
        self._checked_style = None
        self.last_style = None
        self._last_persisted_fp = None
        self._last_play_bg_sec = -999.0
        self._bg_stream: nico_renderer.VideoPreviewStream | None = None
        self.line_times: dict[int, list[float]] = {}
        self._apply_config_to_ui()
        self.refresh()

    def _load_initial_config(self) -> n3_model.NicoKaraConfig:
        saved = self.ctx.get_extra('nicokara_studio')
        if isinstance(saved, dict):
            cfg = n3_model.NicoKaraConfig.from_dict(saved)
        else:
            cfg = n3_model.default_config()
            ass_state = self.ctx.get_extra('ass_style')
            if isinstance(ass_state, dict) and ass_state:
                try:
                    n3_model.apply_karaoke_style(cfg, karaoke.Style(**ass_state))
                except Exception:
                    pass
        if self.ctx.cue_font_file:
            cfg.cue_font_file = self.ctx.cue_font_file
        return cfg

    def nico_config(self, persist: bool = True) -> n3_model.NicoKaraConfig:
        if self.ctx.cue_font_file:
            self._nico_cfg.cue_font_file = self.ctx.cue_font_file
        if persist:
            fp = (self.ctx.project_file, self._nico_cfg.fingerprint())
            self._invalidate_changed_style(fp[1])
            if fp != self._last_persisted_fp:
                ass_dict = asdict(n3_model.config_to_karaoke_style(self._nico_cfg))
                extras = dict(self.ctx.extras)
                extras['nicokara_studio'] = self._nico_cfg.to_dict()
                extras['ass_style'] = ass_dict
                try:
                    self.ctx.update(extras=extras, require_save=True)
                except OSError as exc:
                    self.save_state.setText(f'样式未写入工程，请检查文件占用后重试。{exc}')
                    return self._nico_cfg
                self.save_state.setText(
                    '样式已存入工程，无需导出 N3。旧 ASS 和 N3 需重新导出。'
                    if self.ctx.project_file else '样式仅在当前会话中，请保存工程。')
                self._last_persisted_fp = fp
                self.last_style = (self.ctx.project_file, ass_dict)
        return self._nico_cfg

    def _apply_config_to_ui(self) -> None:
        self._syncing_ui = True
        try:
            cfg = self._nico_cfg
            p = cfg.active_preset
            self.preset_combo.clear()
            for i, preset in enumerate(cfg.presets):
                self.preset_combo.addItem(preset.name or f'预设 {i + 1}', i)
            self.preset_combo.setCurrentIndex(cfg.active_preset_index)

            self.brush_editor.set_preset(p)
            self.font.setCurrentFont(QtGui.QFont(p.main_font.font_name))
            self.sw_bold.setChecked(p.main_font.face_name == 'Bold', animate=False)
            self.size.setValue(max(self.size.minimum(), min(self.size.maximum(), p.main_font.size)))
            self.outline.setValue(max(self.outline.minimum(), min(self.outline.maximum(), p.main_font.edge1)))
            self.sw_edge2.setChecked(p.main_font.use_edge2, animate=False)
            self.edge2.setEnabled(p.main_font.use_edge2)
            self.edge2.setValue(max(self.edge2.minimum(), min(self.edge2.maximum(), p.main_font.edge2)))
            self.shadow_size.setValue(p.decor_size if p.decor_kind != 0 else 0)
            self.preroll_spin.setValue(cfg.layout.preroll_sec)
            self.vertical_align.setCurrentIndex(cfg.layout.vertical_align)
            self._set_spacing(cfg.layout)
            self._update_spacing_state()
            self.fit.setChecked(cfg.layout.auto_fit, animate=False)
            self.sw_cue_dots.setChecked(cfg.auto_cue_dots, animate=False)
            self.reading.setCurrentIndex(karaoke.READINGS.index(cfg.reading))
            lay_idx = self.layout_mode.findData(cfg.layout.mode)
            if lay_idx >= 0:
                self.layout_mode.setCurrentIndex(lay_idx)

            # Ruby (Furigana) controls
            self.ruby_font_combo.setCurrentFont(QtGui.QFont(p.ruby_font.font_name))
            self.sw_ruby_bold.setChecked(p.ruby_font.face_name == 'Bold', animate=False)
            self.ruby_size.setValue(max(self.ruby_size.minimum(), min(self.ruby_size.maximum(), p.ruby_font.size)))
            self.ruby_edge1.setValue(max(self.ruby_edge1.minimum(), min(self.ruby_edge1.maximum(), p.ruby_font.edge1)))
            self.sw_ruby_edge2.setChecked(p.ruby_font.use_edge2, animate=False)
            self.ruby_edge2.setEnabled(p.ruby_font.use_edge2)
            self.ruby_edge2.setValue(max(self.ruby_edge2.minimum(), min(self.ruby_edge2.maximum(), p.ruby_font.edge2)))
            self.ruby_gap.setValue(max(self.ruby_gap.minimum(), min(self.ruby_gap.maximum(), cfg.layout.lyrics_ruby_gap)))
            self.sw_ruby_sweep.setChecked(p.ruby_sweep, animate=False)
            ruby_custom = p.ruby_color_mode == 'custom'
            self.sw_ruby_custom_color.setChecked(ruby_custom, animate=False)
            self._set_tier_color_btn(self.ruby_color_btns['before'], p.ruby_before_color, ruby_custom)
            self._set_tier_color_btn(self.ruby_color_btns['after'], p.ruby_after_color, ruby_custom)
            self._set_tier_color_btn(self.ruby_color_btns['edge'], p.ruby_edge_color, ruby_custom)

            # Romaji controls
            self.romaji_font_combo.setCurrentFont(QtGui.QFont(p.romaji_font.font_name))
            self.sw_romaji_bold.setChecked(p.romaji_font.face_name == 'Bold', animate=False)
            case_idx = self.romaji_case.findData(p.romaji_case)
            if case_idx >= 0:
                self.romaji_case.setCurrentIndex(case_idx)
            self.romaji_size.setValue(max(self.romaji_size.minimum(), min(self.romaji_size.maximum(), p.romaji_font.size)))
            self.romaji_edge1.setValue(max(self.romaji_edge1.minimum(), min(self.romaji_edge1.maximum(), p.romaji_font.edge1)))
            self.sw_romaji_edge2.setChecked(p.romaji_font.use_edge2, animate=False)
            self.romaji_edge2.setEnabled(p.romaji_font.use_edge2)
            self.romaji_edge2.setValue(max(self.romaji_edge2.minimum(), min(self.romaji_edge2.maximum(), p.romaji_font.edge2)))
            self.romaji_gap.setValue(max(self.romaji_gap.minimum(), min(self.romaji_gap.maximum(), cfg.layout.lyrics_romaji_gap)))
            self.sw_romaji_sweep.setChecked(p.romaji_sweep, animate=False)
            rom_custom = p.romaji_color_mode == 'custom'
            self.sw_romaji_custom_color.setChecked(rom_custom, animate=False)
            self._set_tier_color_btn(self.romaji_color_btns['before'], p.romaji_before_color, rom_custom)
            self._set_tier_color_btn(self.romaji_color_btns['after'], p.romaji_after_color, rom_custom)
            self._set_tier_color_btn(self.romaji_color_btns['edge'], p.romaji_edge_color, rom_custom)

            self._sync_quick_color_chips()
        finally:
            self._syncing_ui = False

    @staticmethod
    def _set_tier_color_btn(btn: PillButton, hex_color: str, enabled: bool) -> None:
        pix = QtGui.QPixmap(14, 14)
        pix.fill(QtGui.QColor(hex_color))
        btn.setIcon(QtGui.QIcon(pix))
        btn.setProperty('rgb', hex_color)
        btn.setEnabled(enabled)

    def _choose_tier_color(self, tier: str, slot: str) -> None:
        p = self._nico_cfg.active_preset
        attr = f'{tier}_{slot}_color'
        cur = getattr(p, attr, '#FFFFFF')
        col = W.QColorDialog.getColor(QtGui.QColor(cur), self, '选择颜色')
        if not col.isValid():
            return
        hex_c = col.name().upper()
        setattr(p, attr, hex_c)
        btns = self.ruby_color_btns if tier == 'ruby' else self.romaji_color_btns
        self._set_tier_color_btn(btns[slot], hex_c, True)
        self.nico_config(persist=True)
        self._rebuild_timer.start()

    def _sync_quick_color_chips(self) -> None:
        p = self._nico_cfg.active_preset
        self.show_color('before', p.brush('before_fill').representative_color())
        self.show_color('after', p.brush('after_fill').representative_color())
        self.show_color('edge', p.brush('before_edge1').representative_color())

    def _on_preset_selected(self, idx: int) -> None:
        if self._syncing_ui or idx < 0 or idx >= len(self._nico_cfg.presets):
            return
        self._nico_cfg.active_preset_index = idx
        self._apply_config_to_ui()
        self.nico_config(persist=True)
        self._rebuild_timer.start()

    def _show_preset_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header('预设管理')
        menu.add_action('复制为新预设…', lambda: self.duplicate_current_preset(), '基于当前渐变与字体新建独立预设')
        menu.add_action('重命名当前预设…', lambda: self.rename_current_preset())
        menu.add_separator()
        menu.add_action(
            '删除当前预设',
            lambda: self.delete_current_preset(),
            enabled=len(self._nico_cfg.presets) > 1,
            danger=True,
        )
        menu.popup_under(self.btn_preset_mgr)

    def duplicate_current_preset(self, name: str | None = None) -> bool:
        cur = self._nico_cfg.active_preset
        if name is None:
            text, ok = W.QInputDialog.getText(self, '新建预设', '预设名称', text=f'{cur.name} 副本')
            if not ok or not text.strip():
                return False
            name = text.strip()
        else:
            name = name.strip()
            if not name:
                return False
        cloned = deepcopy(cur)
        cloned.name = name
        self._nico_cfg.presets.append(cloned)
        self._nico_cfg.active_preset_index = len(self._nico_cfg.presets) - 1
        self._apply_config_to_ui()
        self.nico_config(persist=True)
        self._rebuild_timer.start()
        self.status.setText(f'已新建预设「{name}」')
        return True

    def rename_current_preset(self, name: str | None = None) -> bool:
        cur = self._nico_cfg.active_preset
        if name is None:
            text, ok = W.QInputDialog.getText(self, '重命名预设', '新名称', text=cur.name)
            if not ok or not text.strip():
                return False
            name = text.strip()
        else:
            name = name.strip()
            if not name:
                return False
        cur.name = name
        self._apply_config_to_ui()
        self.nico_config(persist=True)
        self.status.setText(f'已重命名预设为「{name}」')
        return True

    def delete_current_preset(self) -> bool:
        if len(self._nico_cfg.presets) <= 1:
            self.status.setText('至少需保留 1 套预设')
            return False
        idx = self._nico_cfg.active_preset_index
        removed = self._nico_cfg.presets.pop(idx)
        self._nico_cfg.active_preset_index = max(0, min(len(self._nico_cfg.presets) - 1, idx))
        self._apply_config_to_ui()
        self.nico_config(persist=True)
        self._rebuild_timer.start()
        self.status.setText(f'已删除预设「{removed.name}」')
        return True

    def _on_brush_changed(self) -> None:
        if self._syncing_ui:
            return
        self._sync_quick_color_chips()
        self.nico_config(persist=True)
        self._rebuild_timer.start()

    def _set_spacing(self, layout):
        for name, control in self._spacing_fields.items():
            with QtCore.QSignalBlocker(control):
                control.setValue(getattr(layout, name))

    def _reset_spacing(self):
        self._set_spacing(n3_model.NicoLayoutSpec())
        self._on_layout_changed()

    def _on_layout_changed(self):
        if self._syncing_ui:
            return
        cfg = self._nico_cfg
        cfg.layout.mode = str(self.layout_mode.currentData() or 'dual_stagger')
        cfg.layout.vertical_align = self.vertical_align.currentIndex()
        for name, control in self._spacing_fields.items():
            setattr(cfg.layout, name, control.value())
        self._update_spacing_state()
        self.nico_config(persist=True)
        self._rebuild_timer.start()

    def _update_spacing_state(self):
        self.line_space.setEnabled(self._nico_cfg.layout.mode != 'single_bottom')
        self.vertical_margin.setEnabled(self._nico_cfg.layout.vertical_align != 1)

    def _on_font_changed(self, tier, font):
        # Font database refreshes can change the combo without a user selection.
        if not self._syncing_ui:
            getattr(self._nico_cfg.active_preset, tier).font_name = font.family()
            self._on_style_control_changed()

    def _on_style_control_changed(self) -> None:
        if self._syncing_ui:
            return
        cfg = self._nico_cfg
        p = cfg.active_preset
        p.main_font.face_name = 'Bold' if self.sw_bold.isChecked() else 'Regular'
        p.main_font.size = self.size.value()
        p.main_font.edge1 = self.outline.value()
        p.main_font.use_edge2 = self.sw_edge2.isChecked()
        self.edge2.setEnabled(p.main_font.use_edge2)
        p.main_font.edge2 = self.edge2.value()

        # Independent Ruby (Furigana) settings
        p.ruby_font.face_name = 'Bold' if self.sw_ruby_bold.isChecked() else 'Regular'
        p.ruby_font.size = self.ruby_size.value()
        p.ruby_font.edge1 = self.ruby_edge1.value()
        p.ruby_font.use_edge2 = self.sw_ruby_edge2.isChecked()
        self.ruby_edge2.setEnabled(p.ruby_font.use_edge2)
        p.ruby_font.edge2 = self.ruby_edge2.value()
        cfg.layout.lyrics_ruby_gap = self.ruby_gap.value()
        p.ruby_sweep = self.sw_ruby_sweep.isChecked()
        ruby_custom = self.sw_ruby_custom_color.isChecked()
        p.ruby_color_mode = 'custom' if ruby_custom else 'follow'
        for btn in self.ruby_color_btns.values():
            btn.setEnabled(ruby_custom)

        # Independent Romaji settings
        p.romaji_font.face_name = 'Bold' if self.sw_romaji_bold.isChecked() else 'Regular'
        p.romaji_case = str(self.romaji_case.currentData() or 'lower')
        p.romaji_font.size = self.romaji_size.value()
        p.romaji_font.edge1 = self.romaji_edge1.value()
        p.romaji_font.use_edge2 = self.sw_romaji_edge2.isChecked()
        self.romaji_edge2.setEnabled(p.romaji_font.use_edge2)
        p.romaji_font.edge2 = self.romaji_edge2.value()
        cfg.layout.lyrics_romaji_gap = self.romaji_gap.value()
        p.romaji_sweep = self.sw_romaji_sweep.isChecked()
        rom_custom = self.sw_romaji_custom_color.isChecked()
        p.romaji_color_mode = 'custom' if rom_custom else 'follow'
        for btn in self.romaji_color_btns.values():
            btn.setEnabled(rom_custom)

        sh = self.shadow_size.value()
        p.decor_kind = 2 if sh > 0 else 0
        p.decor_size = sh
        cfg.layout.preroll_sec = self.preroll_spin.value()
        cfg.layout.auto_fit = self.fit.isChecked()
        cfg.reading = karaoke.READINGS[self.reading.currentIndex()]
        cfg.auto_cue_dots = self.sw_cue_dots.isChecked()
        self.nico_config(persist=True)
        self._rebuild_timer.start()

    def import_n3proj_file(self, path: str | Path, *, announce: bool = True) -> bool:
        try:
            loaded = n3_model.load_n3proj(path)
            if self.ctx.cue_font_file:
                loaded.cue_font_file = self.ctx.cue_font_file
            self._nico_cfg = loaded
            self._apply_config_to_ui()
            self.nico_config(persist=True)
            self._rebuild_compositor()
            if announce:
                self.shell.toast(
                    '已导入 NicoKara 样式',
                    f'{Path(path).name} · 共 {len(loaded.presets)} 套预设（当前：{loaded.active_preset.name}）',
                    tone='ok',
                )
            return True
        except Exception as exc:
            if announce:
                self.shell.toast('无法导入 .n3proj', str(exc), tone='error')
            return False

    def import_n3proj_dialog(self) -> None:
        init = str(Path(self.ctx.nicokara_project).parent) if self.ctx.nicokara_project else str(self.ctx.working_dir())
        chosen, _ = W.QFileDialog.getOpenFileName(self, '导入 NicoKara Maker 3 工程样式', init, N3PROJ)
        if not chosen:
            return
        self.ctx.update(nicokara_project=chosen)
        self.import_n3proj_file(chosen, announce=True)

    def open_in_nicokara(self) -> None:
        target = self.ctx.exports.get('nico_copy') or self.ctx.nicokara_project or ''
        res = nle_launcher.launch_tool('nicokara', target if (target and Path(target).is_file()) else None)
        if res.get('ok'):
            self.shell.toast('已启动 NicoKara Maker 3', res.get('message', ''), tone='ok')
        else:
            self.shell.toast('无法启动 NicoKara Maker 3', res.get('error', ''), tone='warn')

    def _on_lrc_field_changed(self, path: str) -> None:
        if hasattr(self.ctx, 'bind_lyrics'):
            self.ctx.bind_lyrics(path, is_timed=True if path else True)
        else:
            self.ctx.update(timed_lrc=path)

    def _on_video_changed(self, path: str) -> None:
        self._stop_bg_stream()
        update_video(self.ctx, path)
        self._rebuild_compositor()

    def _stop_bg_stream(self) -> None:
        stream = self._bg_stream
        self._bg_stream = None
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass

    def _start_bg_stream(self, start_t: float) -> None:
        self._stop_bg_stream()
        vpath = self.video.path()
        if not vpath or not Path(vpath).is_file():
            return
        if self._bg_canvas is not None:
            w, h = self._bg_canvas
            scale = min(960 / w, 540 / h, 1.0)
            pw = max(2, round(w * scale) & ~1)
            ph = max(2, round(h * scale) & ~1)
        else:
            pw, ph = 640, 360
        try:
            self._bg_stream = nico_renderer.VideoPreviewStream(
                vpath,
                pw,
                ph,
                start_sec=start_t,
                fps=15.0,
                clock_fn=self._current_play_time,
            )
        except Exception:
            self._bg_stream = None

    def _request_bg_frame(self, sec: float) -> None:
        self._bg_seek.stop()
        vpath = self.video.path()
        source = (vpath, _source_stamp(vpath))
        if self._bg_source != source:
            self._bg_source = source
            self._bg_req_id += 1
            self._bg_canvas = None
            self._bg_duration = 0.0
            self._last_bg_bucket = None
            self.stage.set_background(None)
        if not source[1]:
            return
        bucket = int(round(sec * 1000))
        if bucket == self._last_bg_bucket:
            return
        self._last_bg_bucket = bucket
        self._bg_req_id += 1
        req_id = self._bg_req_id
        size = self._bg_canvas
        duration = self._bg_duration

        def _work():
            canvas = size
            length = duration
            try:
                if canvas is None:
                    info = nico_renderer.probe_video_stream(vpath)
                    canvas = info["width"], info["height"]
                    length = info["duration"]
                w, h = canvas
                scale = min(960 / w, 540 / h, 1.0)
                img = nico_renderer.extract_video_frame(vpath, sec, max(2, round(w*scale)), max(2, round(h*scale)))
            except Exception:
                img = None
            if req_id == self._bg_req_id:
                self._bg_frame_ready.emit(req_id, (canvas, img, length))

        threading.Thread(target=_work, daemon=True).start()

    def _on_bg_frame_ready(self, req_id: int, result: object) -> None:
        if req_id != self._bg_req_id:
            return
        canvas, img, self._bg_duration = result
        if canvas and canvas != self._bg_canvas:
            self._bg_canvas = canvas
            self._rebuild_compositor()
        self.stage.set_background(img if isinstance(img, QtGui.QImage) else None)
        if not self.lrc.path() and not self._compositor:
            self.status.setText('仅预览背景视频，已内嵌歌词时请在第 7 步选择「不烧录字幕（直拷）」。'
                                if img is not None else '未能读取此时刻的背景画面。')

    def _rebuild_compositor(self) -> None:
        self._request_bg_frame(self.seconds.value())
        path = self.lrc.path()
        if not path or not Path(path).is_file():
            self._compositor = None
            self._compositor_sig = None
            self.stage.set_compositor(None)
            self._duration_sec = self._bg_duration
            with QtCore.QSignalBlocker(self.scrub):
                self.scrub.setRange(0, round(self._duration_sec * 1000))
                self.scrub.setValue(round(self.seconds.value() * 1000))
            self._update_time_lbl(self.seconds.value())
            return
        try:
            text = lyrics.read_draft(path, main_script=self.ctx.preview_script(path))[0]
            try:
                roles = self.roles_for(path)
            except ValueError:
                roles = None
            cfg = self.nico_config(persist=False)
            # Lay out glyphs at delivery resolution. Scaling rounded half-size
            # font metrics back up shifts long lines and their wipe boundaries.
            width, height = self._bg_canvas or (1920, 1080)
            sig = (
                path,
                width, height,
                hashlib.sha256(text.encode('utf-8')).digest(),
                cfg.fingerprint(),
                hashlib.sha256(repr(roles).encode('utf-8')).hexdigest()[:12],
            )
            if sig == self._compositor_sig and self._compositor is not None:
                return
            comp = nico_renderer.NicoFrameCompositor(text, cfg, width=width, height=height, singer_roles=roles)
            self._compositor = comp
            self._compositor_sig = sig
            self.stage.set_compositor(comp)
            self.stage.set_time(self.seconds.value())
            if comp.lines:
                self._duration_sec = max(2.0, comp.lines[-1].end / 100.0 + 2.0)
                with QtCore.QSignalBlocker(self.scrub):
                    self.scrub.setRange(0, int(round(self._duration_sec * 1000)))
                    self.scrub.setValue(int(round(self.seconds.value() * 1000)))
                self._update_time_lbl(self.seconds.value())
        except Exception as exc:
            self._compositor = None
            self.stage.set_compositor(None)
            self.stage.set_placeholder(str(exc))
            self.status.setText(str(exc))

    def _update_time_lbl(self, sec: float) -> None:
        self.time_lbl.setText(f'{_fmt_time(sec)} / {_fmt_time(self._duration_sec)}')

    def _on_scrub_ms(self, ms: int) -> None:
        sec = ms / 1000.0
        if self._playing:
            self.stop_play()
        with QtCore.QSignalBlocker(self.seconds):
            self.seconds.setValue(sec)
        self.seek_line(sec)
        self._update_time_lbl(sec)
        self.stage.set_time(sec)
        self._bg_seek.start()

    def _on_seconds_changed(self, value: float) -> None:
        self.seek_line(value)
        self._update_time_lbl(value)
        with QtCore.QSignalBlocker(self.scrub):
            self.scrub.setValue(min(self.scrub.maximum(), int(round(value * 1000))))
        self.stage.set_time(value)
        if not self._playing:
            self._bg_seek.start()

    def _on_line_activated(self, idx: int) -> None:
        sec = float(self.lines.itemData(idx) or 0.0)
        if self._playing:
            self.stop_play()
        self.seconds.setValue(sec)

    def _available_audio_tracks(self) -> dict[str, str]:
        """Map preview track keys ('source', 'off', 'chorus') to existing audio files."""
        def _ok(p: str) -> str:
            return str(Path(p).resolve()) if p and Path(p).is_file() else ''

        chorus_cand = _ok(self.ctx.chorus_audio) or _ok(self.ctx.exports.get('backing_vocals', ''))
        return {
            'source': _ok(self.ctx.source_audio),
            'off': _ok(self.ctx.instrumental_audio),
            'chorus': chorus_cand,
        }

    def selected_audio_path(self) -> str:
        tracks = self._available_audio_tracks()
        if self._selected_audio_key in tracks and tracks[self._selected_audio_key]:
            return tracks[self._selected_audio_key]
        for k in ('source', 'chorus', 'off'):
            if tracks[k]:
                return tracks[k]
        return ''

    def _preload_audio_async(self, path: str) -> None:
        if not path or path == self._preloaded_audio or not Path(path).is_file():
            return
        self._preloaded_audio = path

        def _work():
            try:
                self._audio_player.preload(path)
            except Exception:
                pass

        self._audio_player.load_async(_work)

    def _refresh_audio_tracks(self) -> None:
        tracks = self._available_audio_tracks()
        if self._selected_audio_key not in tracks or not tracks[self._selected_audio_key]:
            self._selected_audio_key = next((k for k in ('source', 'chorus', 'off') if tracks[k]), '')

        any_audio = any(tracks.values())
        self.no_audio_hint.setVisible(not any_audio)
        self.sw_audio.setEnabled(any_audio)

        tips_missing = {
            'source': '尚未上传原曲（可在第 2 步或任意页面拖入原唱音频）',
            'off': '尚未制作或导入 Off Vocal（可在第 2 步分离纯伴奏）',
            'chorus': '尚未制作或导入留和声伴奏（可在第 2 步提取独立和声并合成）',
        }
        for key, btn in self.audio_track_btns.items():
            path = tracks[key]
            avail = bool(path)
            selected = avail and key == self._selected_audio_key
            btn.setEnabled(avail)
            btn.setChecked(selected)
            btn.set_variant('primary' if selected else ('soft' if avail else 'default'))
            if avail:
                btn.setToolTip(f'点击切换预览音乐：{Path(path).name}\n{path}')
            else:
                btn.setToolTip(tips_missing[key])

        chosen = self.selected_audio_path()
        if chosen:
            self._preload_audio_async(chosen)

    def current_play_speed(self) -> float:
        val = self.play_speed.currentData() if hasattr(self, 'play_speed') else 1.0
        return float(val) if isinstance(val, (int, float)) and val > 0 else 1.0

    def _on_volume_changed(self, value: int) -> None:
        v = max(0, min(100, int(value)))
        self.vol_lbl.setText(f"{'🔇' if v == 0 else '🔊'} {v}%")
        self._audio_player.set_volume(v / 100.0)

    def _on_speed_changed(self, _idx: int = 0) -> None:
        if not self._playing:
            return
        cur = self._current_play_time()
        sp = self.current_play_speed()
        if self.sw_audio.isChecked():
            aud = self.selected_audio_path()
            if aud and Path(aud).is_file():
                ok = False
                try:
                    ok = bool(self._audio_player.play_window(aud, cur, None, speed=sp))
                except Exception:
                    ok = False
                self._play_anchor_t = self._audio_player.current_time() if ok else cur
                self._play_anchor_wall = time.monotonic()
                return
        self._play_anchor_t = cur
        self._play_anchor_wall = time.monotonic()

    def _current_play_time(self) -> float:
        if self._playing and self.sw_audio.isChecked() and self._audio_player.is_playing:
            return self._audio_player.current_time()
        return self._play_anchor_t + (time.monotonic() - self._play_anchor_wall) * self.current_play_speed()

    def select_audio_track(self, key: str) -> None:
        tracks = self._available_audio_tracks()
        if key not in tracks or not tracks[key]:
            return
        self._selected_audio_key = key
        self._refresh_audio_tracks()
        # Hot-swap audio live without stopping playback, re-anchoring after audio decode
        if self._playing and self.sw_audio.isChecked():
            cur = self._current_play_time()
            ok = False
            try:
                ok = bool(self._audio_player.play_window(tracks[key], cur, None, speed=self.current_play_speed()))
            except Exception:
                ok = False
            self._play_anchor_t = self._audio_player.current_time() if ok else cur
            self._play_anchor_wall = time.monotonic()

    def _on_audio_toggle(self, enabled: bool) -> None:
        if not self._playing:
            return
        cur = self._current_play_time()
        if not enabled:
            self._play_anchor_t = cur
            self._play_anchor_wall = time.monotonic()
            self._audio_player.stop()
        else:
            aud = self.selected_audio_path()
            if aud:
                ok = False
                try:
                    ok = bool(self._audio_player.play_window(aud, cur, None, speed=self.current_play_speed()))
                except Exception:
                    ok = False
                self._play_anchor_t = self._audio_player.current_time() if ok else cur
                self._play_anchor_wall = time.monotonic()

    def toggle_play(self) -> None:
        if self._playing:
            self.stop_play()
        else:
            self.start_play()

    def start_play(self) -> None:
        if self._compositor is None:
            self._rebuild_compositor()
        if self._compositor is None:
            self.status.setText('请先选择有效的逐字 LRC 时间轴')
            return
        self._refresh_audio_tracks()
        start_t = self.seconds.value()
        if start_t >= self._duration_sec - 0.15:
            start_t = 0.0
            self.seconds.setValue(0.0)
        self._playing = True
        self._play_anchor_t = start_t
        self.play.setText('⏸ 暂停')
        if self.sw_audio.isChecked():
            aud = self.selected_audio_path()
            if aud and Path(aud).is_file():
                try:
                    ok = bool(self._audio_player.play_window(aud, start_t, None, speed=self.current_play_speed()))
                    if ok:
                        self._play_anchor_t = self._audio_player.current_time()
                except Exception:
                    pass
        # Anchor wall clock *after* synchronous audio decode/play_window returns
        self._play_anchor_wall = time.monotonic()
        self._start_bg_stream(self._play_anchor_t)
        self.timer.start()

    def stop_play(self) -> None:
        self._playing = False
        self.timer.stop()
        self._stop_bg_stream()
        self._audio_player.stop()
        self.play.setText('▶ 预览')

    def cleanup(self) -> None:
        self._bg_req_id += 1
        self._bg_seek.stop()
        self.stop_play()
        self._audio_player.cleanup()

    def _on_play_tick(self) -> None:
        if not self._playing:
            return
        if self.sw_audio.isChecked() and self._audio_player.is_playing:
            cur = self._audio_player.current_time()
            self._play_anchor_t = cur
            self._play_anchor_wall = time.monotonic()
        else:
            cur = self._play_anchor_t + (time.monotonic() - self._play_anchor_wall) * self.current_play_speed()
        if cur >= self._duration_sec:
            self.stop_play()
            return
        with QtCore.QSignalBlocker(self.seconds):
            self.seconds.setValue(cur)
        with QtCore.QSignalBlocker(self.scrub):
            self.scrub.setValue(min(self.scrub.maximum(), int(round(cur * 1000))))
        self.seek_line(cur)
        self._update_time_lbl(cur)
        self.stage.set_time(cur)
        # Prefer continuous preview video stream during playback; fall back to single-frame seek if unavailable
        if self._bg_stream is not None:
            frame = self._bg_stream.latest_frame()
            if frame is not None:
                self.stage.set_background(frame)
        elif self.video.path() and abs(cur - self._last_play_bg_sec) >= 0.75:
            self._last_play_bg_sec = cur
            self._request_bg_frame(cur)

    def refresh(self):
        self._refresh_audio_tracks()
        path = self.ctx.timed_lrc or self.ctx.active_lyrics()
        set_field(self.lrc, path)
        set_field(self.video, video_path(self.ctx))

        # Keep external cue_font_file synchronized
        if self.ctx.cue_font_file and self.ctx.cue_font_file != self._nico_cfg.cue_font_file:
            self._nico_cfg.cue_font_file = self.ctx.cue_font_file
            self._compositor_sig = None

        # Sync if ass_style was externally updated (e.g. via style_presets load)
        state = self.ctx.get_extra('ass_style') or {}
        identity = (self.ctx.project_file, state)
        if identity != self.last_style:
            switched = self.last_style is None or self.last_style[0] != self.ctx.project_file
            self.last_style = identity
            saved_nico = self.ctx.get_extra('nicokara_studio')
            if switched:
                self._last_persisted_fp = None
                self._nico_cfg = self._load_initial_config()
                self.save_state.setText('已载入工程样式。旧 ASS 和 N3 需重新导出。'
                                        if saved_nico else '样式随工程保存，无需先导出 N3。')
            elif isinstance(saved_nico, dict) and not state:
                self._nico_cfg = n3_model.NicoKaraConfig.from_dict(saved_nico)
            elif state:
                try:
                    style = karaoke.Style(**state)
                    n3_model.apply_karaoke_style(self._nico_cfg, style)
                except Exception:
                    pass
            self._apply_config_to_ui()
            if state:
                try:
                    style = karaoke.Style(**state)
                    self._syncing_ui = True
                    self.font.setCurrentFont(QtGui.QFont(style.font))
                    self.size.setValue(style.size)
                    self.outline.setValue(style.outline)
                    self.fit.setChecked(style.fit, animate=False)
                    self.reading.setCurrentIndex(karaoke.READINGS.index(style.reading))
                    for k in self.colors:
                        self.show_color(k, getattr(style, k))
                    self._syncing_ui = False
                except Exception:
                    self._syncing_ui = False

        main_script = self.ctx.preview_script(path)
        key = (
            self.ctx.project_file,
            path,
            main_script,
            _source_stamp(path),
            _source_stamp(lyrics.reference_path(path)) if path else None,
            self.video.path(), _source_stamp(self.video.path()),
            self._nico_cfg.cue_font_file, _source_stamp(self._nico_cfg.cue_font_file),
            repr(self.ctx.get_extra('singer_roles')),
        )
        if self.cache_key == key:
            if self._checked_style is not None:
                self._invalidate_changed_style(self._nico_cfg.fingerprint())
            return
        self.cache_key = key
        self._checked_style = None
        self.stop_play()
        self.lines.clear()
        self.issues.clear()
        self.issues.hide()
        self.status.setToolTip('')
        self.line_times = {}
        self.status.setText('请先选择带时间轴的歌词')
        if path and Path(path).is_file():
            try:
                draft = lyrics.read_draft(path, main_script=main_script)[0]
                lines, _notes = karaoke.parse_lrc(draft)
                if any(hentaigana_font.contains(line.text) for line in lines):
                    self.lines.setFont(hentaigana_font.qt_fallback(self.lines.font()))
                for line in lines:
                    self.line_times.setdefault(line.number, []).append(line.start / 100)
                    self.lines.addItem(f'{line.start/100:07.2f}   {line.text[:30]}', line.start / 100)
                first_t = lines[0].start / 100
                self._duration_sec = max(2.0, lines[-1].end / 100 + 2.0)
                with QtCore.QSignalBlocker(self.seconds):
                    self.seconds.setValue(first_t)
                self.seek_line(first_t)
                self._rebuild_compositor()
                preset_name = self._nico_cfg.active_preset.name
                self.status.setText(f'共 {len(lines)} 行 · 样式「{preset_name}」')
            except Exception as e:
                self._compositor = None
                self.stage.set_compositor(None)
                self.stage.set_placeholder(str(e))
                self.status.setText(str(e))
        else:
            self._rebuild_compositor()
            self.stage.set_placeholder('选择逐字时间轴开始预览')

    def seek_line(self, value):
        for i in reversed(range(self.lines.count())):
            if (self.lines.itemData(i) or 0) <= value + 0.02:
                self.lines.setCurrentIndex(i)
                return
        self.lines.setCurrentIndex(-1)

    def show_color(self, key, value):
        pix = QtGui.QPixmap(16, 16)
        pix.fill(QtGui.QColor(value))
        button = self.colors[key]
        button.setIcon(QtGui.QIcon(pix))
        button.setProperty('rgb', value)

    def choose(self, key):
        color = W.QColorDialog.getColor(QtGui.QColor(self.colors[key].property('rgb')), self)
        if color.isValid():
            hex_c = color.name().upper()
            self.show_color(key, hex_c)
            brush_map = {'before': 'before_fill', 'after': 'after_fill', 'edge': 'before_edge1'}
            b = self._nico_cfg.active_preset.brush(brush_map[key])
            b.solid_color = hex_c
            b.mode = 'solid'
            self.brush_editor.set_preset(self._nico_cfg.active_preset)
            self.nico_config(persist=True)
            self._rebuild_timer.start()

    @staticmethod
    def line_signature(lines):
        return hashlib.sha256(repr([(l.number, l.text) for l in lines]).encode('utf8')).hexdigest()

    def roles_for(self, path):
        saved = self.ctx.get_extra('singer_roles') or {}
        if not saved.get('assignments'):
            return saved if saved.get('inline_harmony_role') else None
        lines, _ = karaoke.parse_lrc(lyrics.read_draft(path)[0])
        if self.line_signature(lines) != saved.get('signature'):
            raise ValueError('歌词或行号已变化，请打开「声部分色」重新确认分配')
        return saved

    def edit_roles(self):
        from qt_ui.singer_roles import SingerRolesDialog
        try:
            lines, _ = karaoke.parse_lrc(lyrics.read_draft(self.lrc.path())[0])
            signature = self.line_signature(lines)
            settings = deepcopy(self.ctx.get_extra('singer_roles') or {})
            if settings and settings.pop('signature', None) != signature:
                settings['assignments'] = {}
                self.status.setText('歌词已变化，保留声部配色，请重新分配歌词行')
            dialog = SingerRolesDialog(lines, settings or None, parent=self)
            if dialog.exec() == W.QDialog.DialogCode.Accepted and dialog.settings is not None:
                self.ctx.set_extra('singer_roles', dict(dialog.settings, signature=signature))
                self.stop_play()
                self._compositor_sig = None
                self._rebuild_compositor()
                self.status.setText('声部配置已更新，实时预览与导出均已同步生效。')
        except Exception as exc:
            self.status.setText(str(exc))

    def style_data(self, persist=True):
        """Return synced karaoke.Style for ASS export, AE JSX, and style_presets compatibility."""
        size_clamped = max(24, min(128, self.size.value()))
        outline_clamped = max(0, min(12, self.outline.value()))
        style = karaoke.Style(
            self.font.currentFont().family(),
            size_clamped,
            outline_clamped,
            fit=self.fit.isChecked(),
            reading=karaoke.READINGS[self.reading.currentIndex()],
            **{k: b.property('rgb') for k, b in self.colors.items()},
        )
        if persist:
            self.ctx.set_extra('ass_style', asdict(style))
            self.ctx.set_extra('nicokara_studio', self._nico_cfg.to_dict())
            self.last_style = (self.ctx.project_file, asdict(style))
        return style

    def jump_issue(self, index):
        if index < 0:
            return
        second = self.issues.itemData(index)
        self.status.setText(self.issues.itemText(index))
        if second is not None:
            self.stop_play()
            self.seconds.setValue(second)

    def _invalidate_changed_style(self, fingerprint):
        if self._checked_style is not None and self._checked_style != fingerprint:
            self._checked_style = None
            self.issues.clear()
            self.issues.hide()
            self.status.setToolTip('')
            self.status.setText('样式已改变，请重新检查整曲。')

    def report(self, notes, *, seconds=None, summary=''):
        self.issues.clear()
        for note in notes:
            match = re.match(r'第\s*(\d+)\s*行(?:\s+(\d+(?:\.\d+)?)s)?', note)
            times = self.line_times.get(int(match[1]), []) if match else []
            if seconds and note in seconds:
                times = [seconds[note]]
            elif match and match[2]:
                times = [float(match[2])]
            for second in times or [None]:
                label = f'{second:.2f}s · {note}' if len(times) > 1 else note
                self.issues.addItem(label, second)
                self.issues.setItemData(self.issues.count() - 1, label, QtCore.Qt.ItemDataRole.ToolTipRole)
        self.issues.setPlaceholderText(f'{self.issues.count()} 项提示，选择可定位的行')
        self.issues.setCurrentIndex(-1)
        self.issues.setVisible(bool(notes))
        details = ' · '.join(notes[:2]) + (f' 等 {len(notes)} 项，悬停查看' if len(notes) > 2 else '')
        self.status.setText(' · '.join(filter(None, (summary, details))) or '未发现超宽行或缺失时间，建议拖动时间轴核对预览')
        self.status.setToolTip('\n'.join(notes))

    def start(self, *, check_only=False):
        self.refresh()
        if not Path(self.lrc.path()).is_file():
            self.status.setText('请先选择逐字 LRC')
            return
        if not check_only:
            self.start_play()
            return
        if not self.check.isEnabled():
            return
        self.stop_play()
        self.issues.clear()
        self.issues.hide()
        self.status.setToolTip('')
        self._checked_style = None
        path, video = self.lrc.path(), self.video.path()
        try:
            roles = deepcopy(self.roles_for(path))
            cfg = deepcopy(self.nico_config(persist=False))
            draft = lyrics.read_draft(path, main_script=self.ctx.preview_script(path))[0]
        except Exception as exc:
            self.status.setText(f'Nico 检查失败，{exc}')
            return
        self._checked_style = cfg.fingerprint()
        key = (self.cache_key, self._checked_style)
        self.roles_button.setEnabled(False)
        self.play.setEnabled(False)
        self.check.setEnabled(False)
        self.status.setText('正在检查 Nico 字幕像素与时间标记…')

        def work():
            try:
                role_notes = []
                if roles:
                    lines, _ = karaoke.parse_lrc(draft)
                    karaoke._role_styles(roles, lines, role_notes)
                result = nico_renderer.inspect_pixels_subprocess(draft, cfg, video, roles)
                if (result.get('engine') != 'nico' or not result.get('samples')
                        or not result.get('line_count') or 'blocking_count' not in result):
                    raise ValueError('未取得有效的 Nico 原生像素报告')
                findings = result['findings']
                notes = list(dict.fromkeys([f['message'] for f in findings] + result['warnings'] + role_notes))
                seconds = {f['message']: f['seconds'] for f in findings if 'seconds' in f}
                canvas = f"{result['width']}×{result['height']}" if video else '默认画布 1920×1080'
                summary = (f"Nico · {canvas} · 共 {result['line_count']} 行，抽查 {len(result['samples'])} 帧，"
                           f"{result['blocking_count']} 项阻断")
            except Exception as e:
                self.ready.emit(key, None, str(e).strip() or '原生像素检查异常退出')
            else:
                self.ready.emit(key, (notes, seconds, summary), '')

        threading.Thread(target=work, daemon=True).start()

    def finish(self, key, result, error):
        self.roles_button.setEnabled(True)
        self.play.setEnabled(True)
        self.check.setEnabled(True)
        self.refresh()
        if key != (self.cache_key, self._checked_style):
            return
        if error:
            self.status.setText(f'Nico 检查失败，{error.splitlines()[-1]}')
            self.status.setToolTip(error)
            return
        notes, seconds, summary = result
        self.report(notes, seconds=seconds, summary=summary)

    def save(self, nico):
        ctx = self.ctx
        try:
            if not Path(self.lrc.path()).is_file():
                raise ValueError('请先选择逐字 LRC')
            main_script = ctx.preview_script(self.lrc.path())
            if nico and main_script is not None:
                raise ValueError("请先在第 3 步另存编辑稿，再导出兼容工程。变体假名请使用内置 Nico 或 ASS。")
            ext = '.n3proj' if nico else '.ass'
            folder = default_dir(ctx)
            folder.mkdir(parents=True, exist_ok=True)
            output, _ = W.QFileDialog.getSaveFileName(
                self,
                '保存兼容 .n3proj 工程' if nico else '导出逐字 ASS 字幕',
                str(folder / (Path(self.lrc.path()).stem + ext)),
                N3PROJ if nico else ASS,
                options=W.QFileDialog.Option.DontConfirmOverwrite,
            )
            if not output:
                return
            if nico:
                cfg = self.nico_config(persist=True)
                try:
                    roles = self.roles_for(self.lrc.path())
                except ValueError:
                    roles = None
                tpl = ctx.nicokara_project if (ctx.nicokara_project and Path(ctx.nicokara_project).is_file()) else None
                out_p, notes = n3_model.save_n3proj(
                    cfg,
                    self.lrc.path(),
                    output,
                    template_path=tpl,
                    video_path=self.video.path() or '',
                    audio_path=self.selected_audio_path() or ctx.primary_audio() or '',
                    singer_roles=roles,
                )
                mode_hint = '已基于模板更新' if tpl else '已生成 .n3proj'
                self.status.setText(' · '.join(notes) if notes else f'{mode_hint}：{out_p.name}')
                output = str(out_p)
            else:
                roles = self.roles_for(self.lrc.path())
                notes = karaoke.write_ass(self.lrc.path(), output, self.style_data(), singer_roles=roles, main_script=main_script)
                ctx.set_extra(
                    'ass_input',
                    {
                        'path': self.lrc.path(),
                        'main_script': main_script,
                        'mtime': Path(self.lrc.path()).stat().st_mtime_ns,
                        'ass': output,
                        'style': ctx.get_extra('ass_style'),
                        'ruby_layout': 2,
                        'roles': ctx.get_extra('singer_roles'),
                    },
                )
                self.report(notes)
            ctx.update(exports={**ctx.exports, ('nico_copy' if nico else 'karaoke_ass'): output})
            self.shell.toast('已保存新文件', output, tone='ok')
        except Exception as e:
            self.shell.toast('无法生成文件', str(e), tone='error')


DEFAULT_UPLOAD_URL = 'https://member.bilibili.com/platform/upload/video/frame'
UPLOAD_URL_PRESETS: tuple[tuple[str, str], ...] = (
    ('B站投稿后台', DEFAULT_UPLOAD_URL),
    ('YouTube Studio', 'https://studio.youtube.com/'),
    ('Niconico 投稿', 'https://www.upload.nicovideo.jp/garage/videos'),
)


def normalize_upload_url(raw: str) -> str:
    """Validate and normalize a user-configured upload portal URL (http/https only)."""
    import re
    from urllib.parse import urlparse

    text = (raw or '').strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError('投稿网址不能为空或包含空格')
    # Only prepend https:// when no explicit scheme (e.g. javascript:, file:, mailto:) is present
    if '://' not in text:
        if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', text):
            raise ValueError('仅支持 http:// 或 https:// 网址')
        text = 'https://' + text
    parsed = urlparse(text)
    host = (parsed.hostname or '').strip('.')
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc or (host != 'localhost' and '.' not in host):
        raise ValueError('请输入有效的 http:// 或 https:// 网址')
    return text


def load_upload_url() -> str:
    import lyric_files

    saved = lyric_files.load_preferences().get('upload_url')
    if isinstance(saved, str) and saved.strip():
        try:
            return normalize_upload_url(saved)
        except ValueError:
            pass
    return DEFAULT_UPLOAD_URL


def save_upload_url(raw: str) -> str:
    import lyric_files

    norm = normalize_upload_url(raw)
    lyric_files.save_preferences(upload_url=norm)
    return norm


class Delivery(GlassCard):
    """Step 7 multi-version delivery supporting native NicoKara gradient engine, ASS, and stream-copy."""

    done = QtCore.Signal(object, str)
    progress = QtCore.Signal(str)
    hw_encoders_ready = QtCore.Signal(list)

    def __init__(self, ctx, shell):
        super().__init__(
            '成品视频',
            hint='默认使用 NicoKara 渲染（渐变、双描边），画面仅编码一次供多版本复用；也可切换标准 ASS 或直拷视频流。音画时长差超过 0.5 秒会停止。',
        )
        self.ctx, self.shell = ctx, shell
        self.video = PathField('画面', '选择视频或使用第 6 步导出的背景', 'open_file', MOVIES)
        self.video.changed.connect(lambda p: update_video(ctx, p))

        # Subtitle engine & optional GPU H.264 encoder selector
        self.sub_engine = W.QComboBox()
        self.sub_engine.addItem('NicoKara 渲染（渐变 / 双描边）', 'nico')
        self.sub_engine.addItem('标准 ASS (libass)', 'ass')
        self.sub_engine.addItem('不烧录字幕（直拷）', 'none')
        self.sub_engine.currentIndexChanged.connect(self._on_engine_changed)

        self.video_encoder = W.QComboBox()
        self.video_encoder.setToolTip('默认 CPU libx264 最稳定；选择自动或 GPU 编码可加速 1080p60 渲染（自动模式下硬件失败会回退 CPU）')
        self.video_encoder.addItem('CPU (libx264 · 最稳)', 'libx264')
        self.video_encoder.addItem('自动硬件加速 (GPU 优先)', 'auto')
        for enc_key, enc_lbl in nico_renderer.H264_HW_CANDIDATES:
            self.video_encoder.addItem(f'{enc_lbl}（检测中…）', enc_key)
            item = self.video_encoder.model().item(self.video_encoder.count() - 1)
            if item is not None:
                item.setEnabled(False)
        self.video_encoder.currentIndexChanged.connect(self._on_encoder_changed)
        self.hw_encoders_ready.connect(self._apply_hw_encoders)

        self.sub = PathField('ASS 字幕', '标准 ASS 模式时选择 .ass 文件', 'open_file', ASS)
        self.sub.changed.connect(self.set_ass)
        self.folder = PathField('交付目录', '另选目录可避免同名冲突', 'open_dir')
        self.folder.changed.connect(lambda p: ctx.update(extras={**ctx.extras, 'delivery_dir': p}))

        self.body.addWidget(self.video)
        self.body.addLayout(row(
            '字幕引擎', self.sub_engine,
            '视频编码', self.video_encoder,
            InfoHint('渲染步骤 5 的多色标渐变、双描边、振假名与 ● 提示点，画面仅编码一次供多版本复用。', parent=self),
            None,
        ))
        self.body.addWidget(self.sub)
        self.body.addWidget(self.folder)

        self.switches = {
            k: ToggleSwitch(False, label)
            for k, label in [('on', '原唱'), ('off', '伴奏'), ('chorus', '留和声')]
        }
        self.mode = W.QComboBox()
        self.mode.addItems(['MKV · 原音轨直拷', 'MP4 · AAC 256k'])
        import workflow_state as _ws
        if _ws.load_app_settings().get('default_delivery_format') == 'mp4':
            self.mode.setCurrentIndex(1)
        self.body.addLayout(row(*self.switches.values(), None, self.mode))
        self.version_summary = W.QLabel()
        self.version_summary.setWordWrap(True)
        self.version_summary.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.body.addWidget(self.version_summary)
        self.folder.changed.connect(self._version_summary)

        self.sync = ToggleSwitch(False, '应用偏移与增益', hint='对目标音轨应用第 2 步计算的偏移和响度增益')
        self.mode.currentIndexChanged.connect(self.refresh_sync)
        for switch in self.switches.values():
            switch.toggled.connect(self.refresh_sync)

        # Optional post-delivery local NLE handoff (user opt-in, default off)
        self.sw_open_nle = ToggleSwitch(False, '完成后用本地软件打开')
        self.nle_combo = W.QComboBox()
        self._populate_nle_combo()
        self.nle_combo.setEnabled(False)
        self.sw_open_nle.toggled.connect(self.nle_combo.setEnabled)
        self.audit = PillButton('核对已交付版本', variant='soft')
        self.audit.setToolTip('按勾选版本、格式和目录完整解码，核对视频流与各自原始音轨。已主动应用的偏移也会计入差值。')
        self.audit.clicked.connect(self.audit_versions)
        self.pcm_remux = PillButton('Adobe 无损音轨封装…', variant='soft')
        self.pcm_remux.setToolTip('将另行导出的 PCM WAV 或 AIFF 与 Adobe 成片直拷封装为 MKV。')
        self.pcm_remux.clicked.connect(self.open_adobe_pcm)
        self.body.addLayout(row(self.sw_open_nle, self.nle_combo, None, self.audit))
        self.body.addLayout(row(self.pcm_remux, None))

        self.go = PillButton('开始交付', variant='primary')
        self.stop = PillButton('取消', variant='ghost')
        self.open_folder = PillButton('打开目录', variant='soft')
        self.open_folder.clicked.connect(self.open_outputs)
        self.btn_upload = PillButton('打开投稿页', variant='soft')
        self.btn_upload.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_upload.clicked.connect(self.open_upload_page)
        self.btn_upload_cfg = PillButton('投稿网址 ▾', variant='ghost')
        self.btn_upload_cfg.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_upload_cfg.setToolTip('切换预设或自定义投稿后台网址')
        self.btn_upload_cfg.clicked.connect(self._show_upload_url_menu)
        self._refresh_upload_tooltip()
        self.stop.hide()
        self.go.clicked.connect(self.start)
        self.cancel = threading.Event()
        self.stop.clicked.connect(self.cancel.set)
        self.body.addLayout(row(self.sync, None, self.btn_upload, self.btn_upload_cfg, self.open_folder, self.stop, self.go))

        self.message = W.QLabel()
        self.message.setWordWrap(True)
        self.message.setProperty('role', 'muted')
        self.body.addWidget(self.message)
        self.progress.connect(self._show_delivery_progress)
        self.done.connect(self.finish)
        self.inputs = None
        self._active_delivery = None
        self.running = False
        self._probe_hw_encoders_async()
        self.refresh()

    def _probe_hw_encoders_async(self) -> None:
        if nico_renderer._HW_H264_CACHE is not None:
            self._apply_hw_encoders(list(nico_renderer._HW_H264_CACHE))
            return
        app = W.QApplication.instance()
        if app is not None and app.platformName().lower() in ('offscreen', 'minimal'):
            return

        def _work():
            try:
                found = nico_renderer.detect_hw_h264_encoders()
            except Exception:
                found = []
            try:
                self.hw_encoders_ready.emit(found)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _apply_hw_encoders(self, found: list) -> None:
        avail = set(found or [])
        for enc_key, enc_lbl in nico_renderer.H264_HW_CANDIDATES:
            idx = self.video_encoder.findData(enc_key)
            if idx < 0:
                continue
            ok = enc_key in avail
            self.video_encoder.setItemText(idx, f'{enc_lbl}（✓ 可用）' if ok else f'{enc_lbl}（未检测到）')
            item = self.video_encoder.model().item(idx)
            if item is not None:
                item.setEnabled(ok)
        if not avail and self.video_encoder.currentData() not in ('libx264', 'auto'):
            with QtCore.QSignalBlocker(self.video_encoder):
                self.video_encoder.setCurrentIndex(0)

    def _on_encoder_changed(self, _index: int = 0) -> None:
        enc = self.video_encoder.currentData() or 'libx264'
        self.ctx.set_extra('delivery_encoder', enc)

    def _populate_nle_combo(self) -> None:
        self.nle_combo.clear()
        for info in nle_launcher.available_tools():
            tag = '✓ 已检测' if info['found'] else '未安装'
            self.nle_combo.addItem(f"{info['label']}（{tag}）", info['key'])

    def _on_engine_changed(self, _index: int = 0) -> None:
        eng = self.sub_engine.currentData()
        self.sub.setVisible(eng == 'ass')
        self.video_encoder.setEnabled(eng != 'none')
        self.ctx.set_extra('delivery_sub_engine', eng)
        self._update_status_summary()

    def _update_status_summary(self) -> None:
        if self.running and self._active_delivery == self._song_identity():
            return
        eng = self.sub_engine.currentData()
        if eng == 'nico':
            lrc = self.ctx.timed_lrc or self.ctx.active_lyrics()
            saved = self.ctx.get_extra('nicokara_studio')
            cfg = n3_model.NicoKaraConfig.from_dict(saved) if isinstance(saved, dict) else n3_model.default_config()
            if lrc and Path(lrc).is_file():
                self.message.setText(
                    f"NicoKara 渲染（「{cfg.active_preset.name}」）· {Path(lrc).name}，各版本共用画面"
                )
            else:
                self.message.setText('未绑定第 4 步逐字时间轴 LRC')
        elif eng == 'ass':
            self.message.setText('将烧录 ASS，画面仅编码一次' if self.sub.path() else '请选择 ASS 字幕文件')
        else:
            self.message.setText('不烧录字幕，直拷视频流')

    def _refresh_upload_tooltip(self) -> None:
        url = load_upload_url()
        preset_name = next((name for name, u in UPLOAD_URL_PRESETS if u == url), '')
        lbl = f'打开投稿页（{preset_name}）' if preset_name else '打开投稿页'
        self.btn_upload.setToolTip(f'{lbl}\n{url}')

    def open_upload_page(self) -> bool:
        url = load_upload_url()
        ok = QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))
        if ok:
            self.shell.toast('已在浏览器打开投稿页', url, tone='info')
        else:
            self.shell.toast('无法打开浏览器', url, tone='warn')
        return bool(ok)

    def _set_upload_preset(self, url: str, label: str) -> None:
        saved = save_upload_url(url)
        self._refresh_upload_tooltip()
        self.shell.toast('投稿网址已更新', f'{label} · {saved}', tone='ok')

    def _show_upload_url_menu(self) -> None:
        current = load_upload_url()
        menu = FrostedMenu(self)
        menu.add_header('投稿后台网址')
        for name, url in UPLOAD_URL_PRESETS:
            mark = '✓ ' if url == current else ''
            menu.add_action(f'{mark}{name}', lambda u=url, n=name: self._set_upload_preset(u, n), url)
        menu.add_separator()
        menu.add_action('自定义投稿网址…', self._edit_custom_upload_url, current)
        menu.popup_under(self.btn_upload_cfg)

    def _edit_custom_upload_url(self) -> None:
        dlg = W.QDialog(self)
        dlg.setWindowTitle('自定义投稿网址')
        dlg.resize(520, 200)
        lay = W.QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        card = GlassCard('投稿后台网址', hint='点击「打开投稿页」时将在系统默认浏览器打开该链接，支持 http / https。', parent=dlg)
        edit = W.QLineEdit(load_upload_url(), card)
        edit.setPlaceholderText(DEFAULT_UPLOAD_URL)
        card.body.addWidget(edit)
        lay.addWidget(card)

        foot = W.QHBoxLayout()
        b_reset = PillButton('恢复 B站默认', variant='ghost', parent=dlg)
        b_reset.clicked.connect(lambda: edit.setText(DEFAULT_UPLOAD_URL))
        b_cancel = PillButton('取消', variant='ghost', parent=dlg)
        b_cancel.clicked.connect(dlg.reject)
        b_save = PillButton('保存', variant='primary', parent=dlg)

        def _save():
            try:
                saved = save_upload_url(edit.text())
            except ValueError as exc:
                self.shell.toast('网址格式无效', str(exc), tone='warn')
                return
            self._refresh_upload_tooltip()
            self.shell.toast('投稿网址已保存', saved, tone='ok')
            dlg.accept()

        b_save.clicked.connect(_save)
        edit.returnPressed.connect(_save)
        foot.addWidget(b_reset)
        foot.addStretch(1)
        foot.addWidget(b_cancel)
        foot.addWidget(b_save)
        lay.addLayout(foot)
        dlg.exec()

    def open_outputs(self):
        folder = Path(self.folder.path())
        if folder.is_dir():
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder)))
        else:
            self.shell.toast('交付目录尚未生成', tone='info')

    def set_ass(self, path):
        self.ctx.set_extra('delivery_ass', {'path': path, 'source': self.ctx.exports.get('karaoke_ass', '')})
        self._update_status_summary()

    def _version_summary(self, *_):
        selected = {k: Path(self.inputs[k]) for k, b in self.switches.items()
                    if b.isChecked() and (self.inputs or {}).get(k)}
        basenames = [p.name.casefold() for p in selected.values()]
        names = [f'{delivery.VERSIONS[k]}（{p if basenames.count(p.name.casefold()) > 1 else p.name}）'
                 for k, p in selected.items()]
        self.version_summary.setText(
            ('本次交付 ' + '、'.join(names) if names else '尚未选择交付音轨')
            + '\n目标目录 ' + (self.folder.path() or '未选择') + '。第六步 MAD 仅作底片。')

    def refresh_sync(self):
        self._version_summary()
        sync = self.ctx.audio_sync
        selected = [p for k, p in (self.inputs or {}).items() if self.switches[k].isChecked()]
        valid = (
            self.mode.currentIndex() == 1
            and bool(sync.get('target_path'))
            and bool(sync.get('ref_path') and self.ctx.source_audio)
            and Path(sync['ref_path']).resolve() == Path(self.ctx.source_audio).resolve()
            and Path(sync['target_path']).resolve() in {Path(p).resolve() for p in selected if p}
        )
        self.sync.setEnabled(valid)
        if not valid:
            self.sync.setChecked(False, animate=False)
        self.sync.setToolTip(
            ('目标 ' + str(sync.get('target_path')) + '，请先复核第 2 步分析结果')
            if valid
            else '选择 MP4，并在第 2 步用原唱作参考分析当前目标轨道'
        )

    def _song_identity(self):
        ctx = self.ctx
        return (ctx.project_file, ctx.source_audio, ctx.instrumental_audio, ctx.chorus_audio)

    def _show_delivery_progress(self, message):
        if self.running and self._active_delivery == self._song_identity():
            self.message.setText(message)

    def _check_delivery_inputs(self):
        if self.running:
            return False
        if self._displayed_song != self._song_identity():
            self.refresh()
            self.shell.toast('音轨已变更', '请核对当前歌曲、交付版本和目录后重试。', tone='warn')
            return False
        return True

    def refresh(self):
        ctx = self.ctx
        set_field(self.video, video_path(ctx))
        generated = ctx.exports.get('karaoke_ass', '')
        chosen = ctx.get_extra('delivery_ass') or {}
        set_field(self.sub, chosen.get('path', '') if chosen.get('source') == generated else generated)
        set_field(self.folder, ctx.get_extra('delivery_dir') or str(default_dir(ctx) / 'karaoke'))
        self._refresh_upload_tooltip()

        import workflow_state as _ws
        app_cfg = _ws.load_app_settings()
        saved_eng = ctx.get_extra('delivery_sub_engine')
        if saved_eng in ('nico', 'ass', 'none'):
            idx = self.sub_engine.findData(saved_eng)
        else:
            pref_eng = app_cfg.get('default_delivery_engine', 'nico')
            lrc = ctx.timed_lrc or ctx.active_lyrics()
            if pref_eng == 'none':
                idx = self.sub_engine.findData('none')
            elif pref_eng == 'ass' and self.sub.path():
                idx = self.sub_engine.findData('ass')
            elif lrc and Path(lrc).is_file():
                idx = self.sub_engine.findData(pref_eng if pref_eng in ('nico', 'ass') else 'nico')
            elif self.sub.path():
                idx = self.sub_engine.findData('ass')
            else:
                idx = self.sub_engine.findData('none')
        if idx >= 0:
            with QtCore.QSignalBlocker(self.sub_engine):
                self.sub_engine.setCurrentIndex(idx)
        self.sub.setVisible(self.sub_engine.currentData() == 'ass')
        self.video_encoder.setEnabled(self.sub_engine.currentData() != 'none')
        saved_enc = ctx.get_extra('delivery_encoder')
        if isinstance(saved_enc, str):
            enc_idx = self.video_encoder.findData(saved_enc)
            if enc_idx >= 0:
                enc_item = self.video_encoder.model().item(enc_idx)
                if enc_item is None or enc_item.isEnabled():
                    with QtCore.QSignalBlocker(self.video_encoder):
                        self.video_encoder.setCurrentIndex(enc_idx)

        self._displayed_song = self._song_identity()
        inputs = dict(on=ctx.source_audio, off=ctx.instrumental_audio, chorus=ctx.chorus_audio)
        for k, b in self.switches.items():
            ok = Path(inputs[k]).is_file()
            if not self.inputs or inputs[k] != self.inputs[k] or not ok or not b.isEnabled():
                b.setChecked(ok, animate=False)
            b.setEnabled(ok)
            b.setToolTip(inputs[k] if ok else '请在第 2 步准备此音轨')
        self.inputs = inputs
        self.refresh_sync()
        self._update_status_summary()

    def open_adobe_pcm(self):
        from qt_ui.adobe_pcm_dialog import AdobePCMDialog
        AdobePCMDialog(self).exec()

    def audit_versions(self):
        if not self._check_delivery_inputs():
            return
        from qt_ui.workflow_tools import Report
        from delivery_audit import inspect_versions
        tracks = {k: self.inputs[k] for k, b in self.switches.items() if b.isChecked()}
        if not tracks or not self.folder.path():
            self.shell.toast('请先选择版本和交付目录', tone='warn')
            return
        fmt = ('mkv', 'mp4')[self.mode.currentIndex()]
        files = {k: Path(self.folder.path()) / f'{delivery.VERSIONS[k]}.{fmt}' for k in tracks}
        stop = threading.Event()
        def inspect(progress):
            return inspect_versions(files, tracks, cancelled=stop.is_set, progress=progress)
        Report(self, '核对已交付版本', inspect, cancel=stop).exec()

    def start(self):
        if not self._check_delivery_inputs():
            return
        song = self._displayed_song
        tracks = {k: self.inputs[k] for k, b in self.switches.items() if b.isChecked()}
        if not tracks or not self.video.path() or not self.folder.path():
            self.shell.toast('请先选择画面、音轨和目录', tone='warn')
            return
        video, folder = self.video.path(), self.folder.path()
        eng = self.sub_engine.currentData()

        ass = None
        nico_cfg = None
        nico_lrc = None
        nico_roles = None

        if eng == 'nico':
            lrc = self.ctx.timed_lrc or self.ctx.active_lyrics()
            if not lrc or not Path(lrc).is_file():
                self.shell.toast('缺少逐字时间轴', '请先在第 4 步保存逐字 LRC，或切换字幕引擎。', tone='warn')
                return
            saved = self.ctx.get_extra('nicokara_studio')
            nico_cfg = n3_model.NicoKaraConfig.from_dict(saved) if isinstance(saved, dict) else n3_model.default_config()
            if self.ctx.cue_font_file:
                nico_cfg.cue_font_file = self.ctx.cue_font_file
            if nico_cfg.cue_font_file and not nico_renderer.load_custom_font_family(nico_cfg.cue_font_file):
                self.shell.toast('提示点字体缺失或不可用', '请在第 5 步重新选择字体。', tone='warn')
                return
            if self.ctx.preview_script(lrc) is not None:
                self.shell.toast('主歌词字形尚未保存', '请在第 3 步另存编辑稿后再渲染，以匹配第 5 步的预览。', tone='warn')
                return
            nico_lrc = lrc
            saved_roles = self.ctx.get_extra('singer_roles') or {}
            if saved_roles:
                stale_roles = False
                try:
                    lines, _ = karaoke.parse_lrc(lyrics.read_draft(lrc)[0])
                    if not saved_roles.get('assignments') or Studio.line_signature(lines) == saved_roles.get('signature'):
                        nico_roles = saved_roles
                    else:
                        stale_roles = True
                except Exception:
                    stale_roles = bool(saved_roles.get('assignments'))
                    nico_roles = None
                if stale_roles:
                    ans = W.QMessageBox.question(
                        self,
                        '声部分色可能已过期',
                        '歌词正文或行序已变动，当前声部分色分配已失效。是否忽略声部分色并以默认配色继续渲染？（选「否」可返回第 5 步重新确认分配）',
                        W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No,
                        W.QMessageBox.StandardButton.No,
                    )
                    if ans != W.QMessageBox.StandardButton.Yes:
                        return
        elif eng == 'ass':
            ass = self.sub.path()
            if not ass:
                self.shell.toast('请选择 ASS 字幕文件', tone='warn')
                return
            source = self.ctx.get_extra('ass_input') or {}
            if ass and source.get('ass') == ass:
                lrc = self.ctx.timed_lrc or self.ctx.active_lyrics()
                changed = (
                    source['path'] != lrc
                    or not Path(lrc).is_file()
                    or Path(lrc).stat().st_mtime_ns != source['mtime']
                    or source.get('main_script') != self.ctx.preview_script(lrc)
                    or source.get('roles') != self.ctx.get_extra('singer_roles')
                    or source.get('style') != self.ctx.get_extra('ass_style')
                )
                old_ruby = (source.get('style') or {}).get('reading') in ('kana', 'both') and source.get('ruby_layout') != 2
                question = (
                    '这份 ASS 使用旧版整行假名。返回第 5 步重新导出可对齐汉字。仍使用旧文件吗？'
                    if old_ruby
                    else '时间轴或预览样式已经变动。仍使用上次导出的 ASS 吗？'
                )
                if (
                    (changed or old_ruby)
                    and W.QMessageBox.question(
                        self,
                        '字幕可能已过期',
                        question,
                        W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No,
                        W.QMessageBox.StandardButton.No,
                    )
                    != W.QMessageBox.StandardButton.Yes
                ):
                    return

        fmt = ('mkv', 'mp4')[self.mode.currentIndex()]
        encoder = self.video_encoder.currentData() or 'libx264'
        sync = dict(self.ctx.audio_sync) if self.sync.isChecked() else None
        if song != self._song_identity():
            self.refresh()
            self.shell.toast('歌曲已变更，请重新确认交付版本', tone='warn')
            return
        self._active_delivery = song
        self.expected_files = {'karaoke_' + key for key in tracks}
        self.running = True
        self.cancel.clear()
        self.stop.show()
        self.go.setEnabled(False)
        self.audit.setEnabled(False)
        self.message.setText('正在检查输入时长…')

        def work():
            try:
                files = delivery.deliver(
                    video,
                    tracks,
                    folder,
                    ass=ass,
                    fmt=fmt,
                    sync=sync,
                    nico_config=nico_cfg,
                    nico_lrc=nico_lrc,
                    nico_roles=nico_roles,
                    encoder=encoder,
                    progress=self.progress.emit,
                    cancelled=self.cancel.is_set,
                )
                self.done.emit(files, '')
            except Exception as e:
                self.done.emit(None, str(e))

        threading.Thread(target=work, daemon=True).start()

    def finish(self, files, error):
        song, self._active_delivery = self._active_delivery, None
        self.running = False
        self.stop.hide()
        self.go.setEnabled(True)
        self.audit.setEnabled(True)
        if song is not None and song != self._song_identity():
            self.refresh()
            return
        if not error and (not files or set(files) != getattr(self, 'expected_files', set(files))
                          or any(not Path(p).is_file() for p in files.values())):
            error = '实际输出与所选版本不符，请检查目标目录。'
        if error:
            self.message.setText(error)
            self.shell.toast('交付已停止', error, tone='warn' if self.cancel.is_set() else 'error')
            return
        self.ctx.update(exports={**self.ctx.exports, **files})
        first_out = next(iter(files.values()))
        self.message.setText('本次已交付 ' + '、'.join(Path(p).name for p in files.values()))
        self.shell.toast(f'已交付 {len(files)} 个版本', str(Path(first_out).parent), tone='ok')
        if self.sw_open_nle.isChecked():
            tool_key = self.nle_combo.currentData()
            if tool_key:
                # Pick best matching exported project or delivered video for the chosen local tool
                preferred = nle_launcher.resolve_export_target(
                    self.ctx.exports,
                    tool_key,
                    nicokara_project=self.ctx.nicokara_project,
                    fallback='' if tool_key == 'nicokara' else first_out,
                )
                res = nle_launcher.launch_tool(tool_key, preferred or None)
                if res.get('ok'):
                    self.shell.toast('已调用本地软件', res.get('message', ''), tone='info')
                else:
                    self.shell.toast('无法启动本地软件', res.get('error', ''), tone='warn')
