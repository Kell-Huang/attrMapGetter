"""Shared app metadata, icons, message boxes and QSS loading.

Kept free of widget imports so both the login dialog and the main window
can depend on it without pulling in each other.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from core.settings import resolve_path, section
from core.version import APP_NAME, APP_VERSION  # noqa: F401 - re-exported

APP_TITLE = APP_NAME
APP_SUBTITLE = "Batch fetch and parse Productsup dataflow attributes"
APP_USER_MODEL_ID = "Kell.AttrMapGetter"


def _open_local_folder(path: Path) -> bool:
    """Open a folder in the OS file manager; return whether it was launched."""
    target = path.resolve()
    return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))))


def _app_icon() -> QIcon:
    """Load the application icon (multi-size ICO plus PNG fallback)."""
    icon_dir = Path(__file__).resolve().parent / "icons"
    icon = QIcon()
    for name in ("app.ico", "app.png"):
        path = icon_dir / name
        if path.exists():
            icon.addFile(str(path))
    return icon


def _build_message_box(
    parent: QWidget | None,
    icon: QMessageBox.Icon,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButtons = QMessageBox.Ok,
    default: QMessageBox.StandardButton = QMessageBox.NoButton,
) -> QMessageBox:
    """Create a QMessageBox that explicitly carries the app window icon."""
    box = QMessageBox(parent)
    box.setWindowIcon(_app_icon())
    box.setIcon(icon)
    box.setWindowTitle(title)
    box.setText(text)
    box.setStandardButtons(buttons)
    if default != QMessageBox.NoButton:
        box.setDefaultButton(default)
    return box


def _show_message(
    parent: QWidget | None,
    icon: QMessageBox.Icon,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButtons = QMessageBox.Ok,
    default: QMessageBox.StandardButton = QMessageBox.NoButton,
) -> QMessageBox.StandardButton:
    box = _build_message_box(parent, icon, title, text, buttons, default)
    box.exec()
    clicked = box.clickedButton()
    if clicked is None:
        return QMessageBox.NoButton
    return box.standardButton(clicked)


def _warning(
    parent: QWidget | None, title: str, text: str
) -> QMessageBox.StandardButton:
    return _show_message(parent, QMessageBox.Warning, title, text)


def _information(
    parent: QWidget | None, title: str, text: str
) -> QMessageBox.StandardButton:
    return _show_message(parent, QMessageBox.Information, title, text)


def _show_message_with_actions(
    parent: QWidget | None,
    icon: QMessageBox.Icon,
    title: str,
    text: str,
    actions: Sequence[tuple[str, str]],
) -> str | None:
    """Show an Ok message box with extra action buttons.

    ``actions`` is a sequence of ``(key, label)`` pairs; returns the key of
    the clicked action button, or None for Ok / Esc / closing the dialog.
    """
    box = _build_message_box(
        parent, icon, title, text, QMessageBox.Ok, QMessageBox.Ok
    )
    buttons: dict[object, str] = {}
    for key, label in actions:
        buttons[box.addButton(label, QMessageBox.ActionRole)] = key
    box.exec()
    clicked = box.clickedButton()
    if clicked is None:
        return None
    return buttons.get(clicked)


def _information_with_actions(
    parent: QWidget | None,
    title: str,
    text: str,
    actions: Sequence[tuple[str, str]],
) -> str | None:
    return _show_message_with_actions(
        parent, QMessageBox.Information, title, text, actions
    )


def _warning_with_actions(
    parent: QWidget | None,
    title: str,
    text: str,
    actions: Sequence[tuple[str, str]],
) -> str | None:
    return _show_message_with_actions(
        parent, QMessageBox.Warning, title, text, actions
    )


def _question(
    parent: QWidget | None,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButtons = QMessageBox.Yes | QMessageBox.No,
    default: QMessageBox.StandardButton = QMessageBox.No,
) -> QMessageBox.StandardButton:
    return _show_message(parent, QMessageBox.Question, title, text, buttons, default)


def _set_windows_app_user_model_id() -> None:
    """Give the process its own taskbar identity when run via python.exe."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            APP_USER_MODEL_ID
        )
    except Exception:  # noqa: BLE001
        pass


def _login_animations_enabled() -> bool:
    """Return False when the OS asks for reduced motion or tests run offscreen."""
    if QApplication.platformName() == "offscreen":
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            enabled = ctypes.c_int(1)
            ok = ctypes.windll.user32.SystemParametersInfoW(
                0x1042, 0, ctypes.byref(enabled), 0
            )
            if ok:
                return bool(enabled.value)
        except Exception:  # noqa: BLE001
            pass
    try:
        return bool(QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateMenu))
    except Exception:  # noqa: BLE001
        return True


def _set_tracking(widget: QWidget, spacing: float) -> None:
    """Set letter spacing; QSS still owns the family and pixel size."""
    font = widget.font()
    font.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
    widget.setFont(font)


def _qcolor(value: object) -> QColor | None:
    """Coerce a QSS qproperty value to a valid QColor (or return None)."""
    try:
        color = value if isinstance(value, QColor) else QColor(value)
    except (TypeError, ValueError):
        return None
    return color if color.isValid() else None


def _set_style_property(widget: QWidget, name: str, value: object) -> None:
    """Set a dynamic QSS property and repolish only when it changed."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Return the singular unit for one item, otherwise the plural form."""
    if count == 1:
        return singular
    return plural if plural is not None else f"{singular}s"


def _progress_count(done: int, total: int, singular: str) -> str:
    """Progress text with a singular/plural unit (e.g. ``1 / 1 channel``)."""
    return f"{done} / {total} {_plural(total, singular)}"


def _format_elapsed(seconds: float) -> str:
    """Human-readable run duration (e.g. ``45s``, ``2m 14s``, ``1h 02m``)."""
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return f"{minutes}m {secs:02d}s"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"{hours}h {minutes:02d}m"


def _load_stylesheet(app: QApplication) -> None:
    style_file = resolve_path(section("paths")["style_file"])
    if style_file.exists():
        try:
            with style_file.open("r", encoding="utf-8") as handle:
                app.setStyleSheet(handle.read())
        except OSError:
            pass
