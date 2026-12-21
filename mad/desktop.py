"""Standalone entry point for the Utatsumugi (歌紡ぎ) lightweight MAD NLE editor (PySide6 default, --legacy-ui Tkinter fallback)."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
PARENT = ROOT.parent
for _p in (str(ROOT), str(PARENT), str(PARENT / "vendor"), str(PARENT / "audio_vendor"), str(PARENT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def show_qt(initial_file: str | None = None) -> int:
    from PySide6 import QtCore, QtWidgets
    import workflow_state as ws
    from qt_ui.mad_editor import QtMadEditorWidget
    from qt_ui.shell import _GradientCanvas
    from qt_ui.theme import THEME, apply_windows_backdrop
    from qt_ui.widgets import FramelessTitleBar, ToastManager

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setStyle("Fusion")
    THEME.apply_to_app()

    win = QtWidgets.QMainWindow()
    win.setWindowFlags(
        QtCore.Qt.WindowType.Window
        | QtCore.Qt.WindowType.FramelessWindowHint
        | QtCore.Qt.WindowType.WindowSystemMenuHint
        | QtCore.Qt.WindowType.WindowMinMaxButtonsHint
    )
    win.setWindowTitle("歌紡ぎ (Utatsumugi) · MAD 轻剪辑工作台")
    win.resize(1340, 840)
    win.setMinimumSize(980, 620)
    toasts = ToastManager(win)

    class _MiniShell:
        def toast(self, title, message="", tone="info", detail="", duration_ms=None):
            toasts.show_toast(title, message, tone=tone, detail=detail, duration_ms=duration_ms)

    canvas = _GradientCanvas(win)
    v = QtWidgets.QVBoxLayout(canvas)
    v.setContentsMargins(0, 0, 0, 0)
    v.setSpacing(0)
    v.addWidget(FramelessTitleBar(win, subtitle="MAD 轻剪辑工作台", parent=canvas))
    editor = QtMadEditorWidget(context=ws.ProjectContext(), shell=_MiniShell(), parent=canvas)
    v.addWidget(editor, 1)
    win.setCentralWidget(canvas)
    apply_windows_backdrop(win, dark=THEME.tokens.is_dark)

    target = initial_file or next((a for a in sys.argv[1:] if not a.startswith("--")), None)
    if target and Path(target).is_file():
        QtCore.QTimer.singleShot(80, lambda: editor.open_project_file(target))

    def _close_ev(ev):
        editor.stop_play()
        if editor.session.dirty:
            ans = QtWidgets.QMessageBox.question(win, "退出", "当前 MAD 工程有未保存修改，确定退出？")
            if ans != QtWidgets.QMessageBox.StandardButton.Yes:
                ev.ignore()
                return
        editor.cleanup()
        ev.accept()

    win.closeEvent = _close_ev
    win.show()
    return app.exec()


def show_legacy_tk(initial_file: str | None = None) -> None:
    import tkinter as tk
    from tkinter import messagebox
    import traceback
    import ui_theme
    import workflow_state as ws
    from editor_view import MadEditorView

    ui_theme.enable_dpi_awareness()
    window = tk.Tk()
    window.title("歌紡ぎ (Utatsumugi)  ·  MAD 轻剪辑工作台 (Legacy)")
    ui_theme.apply_theme(window)
    ui_theme.fit_window(window, 1300, 820, 980, 600)

    def _error(kind, value, tb):
        traceback.print_exception(kind, value, tb)
        messagebox.showerror("操作提示", str(value), parent=window)

    window.report_callback_exception = _error
    editor = MadEditorView(window, context=ws.ProjectContext())
    editor.pack(fill="both", expand=True)
    target = initial_file or next((a for a in sys.argv[1:] if not a.startswith("--")), None)
    if target and Path(target).is_file():
        window.after(80, lambda: editor.open_project_file(target))
    window.protocol("WM_DELETE_WINDOW", lambda: (editor.cleanup(), window.destroy()))
    window.mainloop()


def show(initial_file: str | None = None) -> None:
    if "--legacy-ui" in sys.argv:
        show_legacy_tk(initial_file)
        return
    try:
        show_qt(initial_file)
    except Exception:
        show_legacy_tk(initial_file)


if __name__ == "__main__":
    show()
