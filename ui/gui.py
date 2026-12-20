"""PySide6 desktop entry point.

The GUI implementation lives in sibling modules so each concern can be
read on its own:

* ``ui.theme``        app metadata, icons, message boxes, QSS loading
* ``ui.widgets``      card/button factories and self-painted panels
* ``ui.login``        LoginWorker and the modal LoginDialog
* ``ui.main_window``  AttrMapGetterWindow and the API worker thread

This module keeps the historical ``ui.gui`` import surface working:
``from ui import gui; gui.run(opts)`` plus the re-exported names below.
"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QSplitter

from core import login as pu_login
from core import secret_store
from core.models import PipelineOptions

from .login import LoginDialog, LoginWorker
from .main_window import AttrMapGetterWindow, _ApiWorker
from .theme import (
    APP_SUBTITLE,
    APP_TITLE,
    APP_USER_MODEL_ID,
    APP_VERSION,
    _app_icon,
    _build_message_box,
    _information,
    _information_with_actions,
    _load_stylesheet,
    _login_animations_enabled,
    _question,
    _set_tracking,
    _set_windows_app_user_model_id,
    _show_message,
    _show_message_with_actions,
    _warning,
    _warning_with_actions,
)
from .widgets import (
    _LoginBrandPanel,
    _MainHeaderBand,
    _StepTicks,
    _make_card,
    _make_flat_button,
    _make_secondary_button,
)
from .worker import PipelineWorker

__all__ = [
    "APP_SUBTITLE",
    "APP_TITLE",
    "APP_USER_MODEL_ID",
    "APP_VERSION",
    "AttrMapGetterWindow",
    "LoginDialog",
    "LoginWorker",
    "PipelineWorker",
    "_ApiWorker",
    "_LoginBrandPanel",
    "_MainHeaderBand",
    "_StepTicks",
    "_app_icon",
    "_build_message_box",
    "_information",
    "_information_with_actions",
    "_load_stylesheet",
    "_login_animations_enabled",
    "_make_card",
    "_make_flat_button",
    "_make_secondary_button",
    "_question",
    "_set_tracking",
    "_set_windows_app_user_model_id",
    "_show_message",
    "_show_message_with_actions",
    "_warning",
    "_warning_with_actions",
]


def run(opts: PipelineOptions | None = None) -> int:
    _set_windows_app_user_model_id()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setApplicationDisplayName(APP_TITLE)
    try:
        app.setDesktopFileName(APP_TITLE)
    except AttributeError:
        pass
    icon = _app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    _load_stylesheet(app)
    window = AttrMapGetterWindow(opts)
    window.show()
    return app.exec()
