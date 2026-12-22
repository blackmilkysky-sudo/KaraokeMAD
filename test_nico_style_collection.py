from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from PySide6 import QtCore, QtWidgets as W

import nico_style_transfer as tr
from n3_model import NicoKaraConfig
from qt_ui import workflow_tools as tools


class CollectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_portable_append_and_roundtrip(self):
        source = NicoKaraConfig()
        source.layout.line_space = 91
        payload = tr.export_collection(source, [0, 1])
        target = NicoKaraConfig()
        target.active_preset_index = 1
        target.layout.preroll_sec = 1.0
        before = target.to_dict()
        out = tr.apply_collection(target, payload, [1], include_layout=True)
        self.assertEqual(NicoKaraConfig.from_dict(out.to_dict()).to_dict(), out.to_dict())
        self.assertEqual(out.active_preset_index, 1)
        self.assertEqual(out.presets[:-1], target.presets)
        self.assertNotEqual(out.presets[-1].name, source.presets[1].name)
        self.assertEqual(out.layout.line_space, 91)
        self.assertEqual(out.layout.preroll_sec, target.layout.preroll_sec)
        self.assertEqual(target.to_dict(), before)
        self.assertEqual(tr.apply_style(target, tr.export_style(source)).active_preset_index, 1)
        bad = deepcopy(payload)
        bad['styles'][0]['lyrics_file'] = 'private.lrc'
        with self.assertRaises(tr.NicoStyleValidationError):
            tr.apply_collection(target, bad, [1])

    def test_qt_explicit_choice_preserves_other_extras(self):
        parent = W.QWidget()
        cfg = NicoKaraConfig()
        ctx = Mock()
        ctx.extras = {'singer_roles': {'assignments': {'1': 'lead'}}, 'ass_style': {'x': 1}}
        studio = Mock()
        studio.ctx = ctx
        studio.nico_config.return_value = cfg
        with patch.object(tools, '_choose_nico_group', return_value=([], False)):
            tools._import_nico_group(studio, tr.export_collection(cfg, [0, 1]))
        ctx.update.assert_not_called()
        with patch.object(tools, '_choose_nico_group', return_value=([1], False)):
            tools._import_nico_group(studio, tr.export_collection(cfg, [0, 1]))
        saved = ctx.update.call_args.kwargs['extras']
        self.assertEqual(saved['singer_roles'], ctx.extras['singer_roles'])
        self.assertEqual(saved['ass_style'], ctx.extras['ass_style'])
        self.assertEqual(len(saved['nicokara_studio']['presets']), len(cfg.presets) + 1)

        def select():
            dlg = self.app.activeModalWidget()
            rows = dlg.findChild(W.QListWidget)
            rows.item(1).setCheckState(QtCore.Qt.CheckState.Checked)
            dlg.findChild(W.QDialogButtonBox).button(W.QDialogButtonBox.StandardButton.Ok).click()

        QtCore.QTimer.singleShot(0, select)
        self.assertEqual(tools._choose_nico_group(parent, 'Test', ['one', 'two']), ([1], False))


    def test_selected_font_preflight_is_advisory_and_read_only(self):
        cfg = NicoKaraConfig()
        style = tr.export_collection(cfg, [0, 1])
        style["styles"][1]["style"]["main_font"]["kana_font_name"] = "Missing Kana Family"
        items = tr.validate_collection(style)
        previous = cfg.to_dict()
        calls = []

        def inspect(selected):
            text = tools._nico_group_preflight(cfg, items, selected, ["Meiryo UI"], False)
            calls.append(text)
            return text

        def select():
            dlg = self.app.activeModalWidget()
            rows = dlg.findChild(W.QListWidget)
            rows.item(1).setCheckState(QtCore.Qt.CheckState.Checked)
            dlg.findChild(W.QDialogButtonBox).button(W.QDialogButtonBox.StandardButton.Ok).click()

        QtCore.QTimer.singleShot(0, select)
        parent = W.QWidget()
        self.assertEqual(tools._choose_nico_group(parent, "Preflight", ["a", "b"], preflight=inspect),
                         ([1], False))
        self.assertNotIn("Missing Kana Family", calls[0])
        self.assertIn("正文假名：Missing Kana Family", calls[-1])
        self.assertIn("样式组不含标题字体", calls[-1])
        self.assertEqual(cfg.to_dict(), previous)
