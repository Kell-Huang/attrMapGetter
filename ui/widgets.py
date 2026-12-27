"""Reusable GUI building blocks: card/button factories and painted panels.

All colours and fonts of the self-painted widgets are driven by
``qproperty-*`` rules in ``style.qss``; the Python defaults below only
apply when the stylesheet is not loaded.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    Property,
    QRect,
    QRectF,
    QRegularExpression,
    QSize,
    Qt,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QPainter,
    QPen,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .theme import APP_TITLE, APP_VERSION, _app_icon, _qcolor, _set_tracking

# QSyntaxHighlighter formats cannot be addressed by QSS; keep these in sync
# with the dark #logTextEdit palette in style.qss.
LOG_LEVEL_COLORS = {
    "INFO": "#9DB3C7",
    "WARNING": "#F2B45C",
    "ERROR": "#FF8B75",
}
LOG_TIMESTAMP_COLOR = "#7E786E"


class _LogHighlighter(QSyntaxHighlighter):
    """Tint timestamps and level tags in the dark activity log."""

    _LINE_RE = QRegularExpression(
        r"^(\[\d{2}:\d{2}:\d{2}\])\s+\[(INFO|WARNING|ERROR)\]"
    )

    def __init__(self, document) -> None:
        super().__init__(document)
        self._timestamp_format = QTextCharFormat()
        self._timestamp_format.setForeground(QColor(LOG_TIMESTAMP_COLOR))
        self._level_formats: dict[str, QTextCharFormat] = {}
        for level, color in LOG_LEVEL_COLORS.items():
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            if level != "INFO":
                fmt.setFontWeight(600)
            self._level_formats[level] = fmt

    def highlightBlock(self, text: str) -> None:  # noqa: N802
        match = self._LINE_RE.match(text)
        if not match.hasMatch():
            return
        self.setFormat(
            match.capturedStart(1),
            match.capturedLength(1),
            self._timestamp_format,
        )
        level = match.captured(2)
        fmt = self._level_formats.get(level)
        if fmt is not None:
            self.setFormat(match.capturedStart(2), match.capturedLength(2), fmt)


def _make_card(
    title: str,
    icon_name: str = "",
    eyebrow: str = "",
    header_widgets: Sequence[QWidget] = (),
) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setProperty("card", True)

    layout = QVBoxLayout(card)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)

    # Header container
    header_widget = QFrame()
    header_widget.setObjectName("cardHeader")
    header_layout = QHBoxLayout(header_widget)
    header_layout.setContentsMargins(20, 14, 20, 10)
    header_layout.setSpacing(12)

    if icon_name:
        icon_path = Path(__file__).resolve().parent / "icons" / f"{icon_name}.svg"
        if icon_path.exists():
            icon_tile = QFrame()
            icon_tile.setObjectName("cardIconTile")
            icon_tile.setFixedSize(30, 30)
            tile_layout = QHBoxLayout(icon_tile)
            tile_layout.setContentsMargins(0, 0, 0, 0)
            icon_label = QLabel(icon_tile)
            icon_label.setPixmap(QIcon(str(icon_path)).pixmap(16, 16))
            icon_label.setFixedSize(16, 16)
            icon_label.setAlignment(Qt.AlignCenter)
            tile_layout.addWidget(icon_label, 0, Qt.AlignCenter)
            header_layout.addWidget(icon_tile, 0, Qt.AlignVCenter)

    text_box = QVBoxLayout()
    text_box.setContentsMargins(0, 0, 0, 0)
    text_box.setSpacing(1)
    if eyebrow:
        eyebrow_label = QLabel(eyebrow)
        eyebrow_label.setObjectName("cardEyebrow")
        _set_tracking(eyebrow_label, 1.2)
        text_box.addWidget(eyebrow_label)

    title_label = QLabel(title)
    title_label.setProperty("panelTitle", True)
    title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    text_box.addWidget(title_label)
    header_layout.addLayout(text_box)

    header_layout.addStretch()

    if header_widgets:
        header_layout.addSpacing(4)
        for widget in header_widgets:
            header_layout.addWidget(widget, 0, Qt.AlignVCenter)

    layout.addWidget(header_widget)
    return card, layout


class _ElidedLabel(QLabel):
    """Single-line label that elides its full text to the available width."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self._shown_text = text
        super().setText(text)
        self.setMinimumWidth(0)
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        self._apply_elide()

    def full_text(self) -> str:
        return self._full_text

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = text
        self._apply_elide()

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        width = self.fontMetrics().horizontalAdvance(self._full_text) + 2
        return QSize(width, hint.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_elide()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.Polish,
        ):
            self._apply_elide()
            self.updateGeometry()

    def _apply_elide(self) -> None:
        full = getattr(self, "_full_text", "")
        width = self.width()
        if width <= 0:
            shown = full
        else:
            shown = self.fontMetrics().elidedText(
                full, Qt.TextElideMode.ElideRight, width
            )
        if shown != getattr(self, "_shown_text", None):
            self._shown_text = shown
            super().setText(shown)


def _make_flat_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setProperty("flat", True)
    return button


def _make_secondary_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setProperty("secondary", True)
    return button


class _StepTicks(QWidget):
    """Three slim bars marking the active stage of the login flow.

    Colours come from ``style.qss`` via ``qproperty-*`` (see the
    ``#loginStepTicks`` rule); the defaults below are a fallback used
    only when the stylesheet is not loaded.
    """

    def __init__(self, total: int = 3, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("loginStepTicks")
        self._total = total
        self._current = 1
        self._active_color = QColor("#FF611E")
        self._done_color = QColor(255, 97, 30, 130)
        self._idle_color = QColor(255, 255, 255, 36)
        self.setFixedHeight(4)
        self.setMinimumWidth(96)

    def _get_active_color(self) -> QColor:
        return self._active_color

    def _set_active_color(self, value: object) -> None:
        color = _qcolor(value)
        if color is not None:
            self._active_color = color
            self.update()

    def _get_done_color(self) -> QColor:
        return self._done_color

    def _set_done_color(self, value: object) -> None:
        color = _qcolor(value)
        if color is not None:
            self._done_color = color
            self.update()

    def _get_idle_color(self) -> QColor:
        return self._idle_color

    def _set_idle_color(self, value: object) -> None:
        color = _qcolor(value)
        if color is not None:
            self._idle_color = color
            self.update()

    activeColor = Property(QColor, _get_active_color, _set_active_color)
    doneColor = Property(QColor, _get_done_color, _set_done_color)
    idleColor = Property(QColor, _get_idle_color, _set_idle_color)

    def set_step(self, step: int) -> None:
        self._current = max(1, min(self._total, step))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        gap = 4.0
        width = (self.width() - gap * (self._total - 1)) / self._total
        for index in range(self._total):
            if index + 1 == self._current:
                color = self._active_color
            elif index + 1 < self._current:
                color = self._done_color
            else:
                color = self._idle_color
            painter.setBrush(color)
            painter.drawRoundedRect(
                QRectF(index * (width + gap), 0.0, width, 3.0), 1.5, 1.5
            )
        painter.end()


class _LoginBrandPanel(QWidget):
    """Dark brand rail: app mark, live step number and drafting-grid texture.

    Palette and ghost-numeral typography are declared in ``style.qss``
    (``#loginBrandPanel`` qproperties); the attributes below are only the
    fallback used when the stylesheet is not loaded.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("loginBrandPanel")
        self.setFixedWidth(204)
        self._step = 1
        self._total_steps = 3
        self._background_color = QColor("#161513")
        self._grid_color = QColor(255, 255, 255, 9)
        self._spine_color = QColor("#FF611E")
        self._ghost_color = QColor(255, 255, 255, 16)
        self._crosshair_color = QColor(255, 255, 255, 45)
        self._numeral_family = "Bahnschrift SemiBold"
        self._numeral_pixel_size = 112

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 26, 22, 24)
        layout.setSpacing(0)

        icon_label = QLabel(self)
        icon_label.setObjectName("loginBrandIcon")
        icon_label.setAttribute(Qt.WA_TranslucentBackground, True)
        pixmap = _app_icon().pixmap(38, 38)
        if not pixmap.isNull():
            icon_label.setPixmap(pixmap)
        layout.addWidget(icon_label, 0, Qt.AlignLeft)
        layout.addSpacing(14)

        name = QLabel("attrMapGetter", self)
        name.setObjectName("loginBrandName")
        layout.addWidget(name)
        layout.addSpacing(5)

        kicker = QLabel("PRODUCTSUP ACCESS", self)
        kicker.setObjectName("loginBrandKicker")
        _set_tracking(kicker, 1.6)
        layout.addWidget(kicker)

        layout.addStretch(1)

        self._counter = QLabel("", self)
        self._counter.setObjectName("loginStepCounter")
        _set_tracking(self._counter, 1.2)
        layout.addWidget(self._counter)
        layout.addSpacing(7)

        self._title = QLabel("", self)
        self._title.setObjectName("loginStepTitle")
        self._title.setWordWrap(True)
        layout.addWidget(self._title)
        layout.addSpacing(8)

        self._caption = QLabel("", self)
        self._caption.setObjectName("loginStepCaption")
        self._caption.setWordWrap(True)
        layout.addWidget(self._caption)
        layout.addSpacing(16)

        self._ticks = _StepTicks(self._total_steps, self)
        layout.addWidget(self._ticks)
        layout.addSpacing(16)

        meta = QLabel(f"{APP_TITLE} · {APP_VERSION}", self)
        meta.setObjectName("loginBrandMeta")
        _set_tracking(meta, 0.3)
        layout.addWidget(meta)

    # -- QSS-driven palette (qproperty-* in style.qss) -------------------

    def _set_color_prop(self, attr: str, value: object) -> None:
        color = _qcolor(value)
        if color is not None:
            setattr(self, attr, color)
            self.update()

    def _get_background_color(self) -> QColor:
        return self._background_color

    def _set_background_color(self, value: object) -> None:
        self._set_color_prop("_background_color", value)

    def _get_grid_color(self) -> QColor:
        return self._grid_color

    def _set_grid_color(self, value: object) -> None:
        self._set_color_prop("_grid_color", value)

    def _get_spine_color(self) -> QColor:
        return self._spine_color

    def _set_spine_color(self, value: object) -> None:
        self._set_color_prop("_spine_color", value)

    def _get_ghost_color(self) -> QColor:
        return self._ghost_color

    def _set_ghost_color(self, value: object) -> None:
        self._set_color_prop("_ghost_color", value)

    def _get_crosshair_color(self) -> QColor:
        return self._crosshair_color

    def _set_crosshair_color(self, value: object) -> None:
        self._set_color_prop("_crosshair_color", value)

    def _get_numeral_family(self) -> str:
        return self._numeral_family

    def _set_numeral_family(self, value: object) -> None:
        family = str(value or "").strip()
        if family:
            self._numeral_family = family
            self.update()

    def _get_numeral_pixel_size(self) -> int:
        return self._numeral_pixel_size

    def _set_numeral_pixel_size(self, value: object) -> None:
        try:
            size = int(value)
        except (TypeError, ValueError):
            return
        if size > 0:
            self._numeral_pixel_size = size
            self.update()

    backgroundColor = Property(
        QColor, _get_background_color, _set_background_color
    )
    gridColor = Property(QColor, _get_grid_color, _set_grid_color)
    spineColor = Property(QColor, _get_spine_color, _set_spine_color)
    ghostColor = Property(QColor, _get_ghost_color, _set_ghost_color)
    crosshairColor = Property(
        QColor, _get_crosshair_color, _set_crosshair_color
    )
    numeralFamily = Property(
        str, _get_numeral_family, _set_numeral_family
    )
    numeralPixelSize = Property(
        int, _get_numeral_pixel_size, _set_numeral_pixel_size
    )

    def set_step(self, step: int, title: str, caption: str) -> None:
        self._step = max(1, min(self._total_steps, step))
        self._counter.setText(f"STEP {self._step:02d} / {self._total_steps:02d}")
        self._title.setText(title)
        self._caption.setText(caption)
        self._ticks.set_step(self._step)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect()
        width = rect.width()
        height = rect.height()
        painter.fillRect(rect, self._background_color)

        # Hairline diagonal grid: drafting-table texture, barely there.
        painter.setPen(QPen(self._grid_color, 1))
        spacing = 18
        for x in range(-height, width + height, spacing):
            painter.drawLine(x, height, x + height, 0)

        # Orange spine on the outer edge.
        painter.fillRect(QRect(0, 0, 3, height), self._spine_color)

        # Oversized ghost numeral: the detail people remember.
        numeral_font = QFont(self._numeral_family)
        numeral_font.setPixelSize(self._numeral_pixel_size)
        painter.setFont(numeral_font)
        painter.setPen(self._ghost_color)
        painter.drawText(
            QRect(width - 144, int(height * 0.32), 130, 112),
            Qt.AlignRight | Qt.AlignVCenter,
            f"{self._step:02d}",
        )

        # Registration crosshair, top right.
        painter.setPen(QPen(self._crosshair_color, 1))
        cx = width - 22
        cy = 24
        painter.drawLine(cx - 5, cy, cx + 5, cy)
        painter.drawLine(cx, cy - 5, cx, cy + 5)
        painter.end()


class _MainHeaderBand(QWidget):
    """Dark brand band across the top of the main window.

    Echoes the login dialog's brand rail (ink background, hairline
    drafting grid, brand-orange spine turned horizontal). Colours come
    from ``style.qss`` (``#mainHeader`` qproperties); the attributes
    below are only the fallback used when the stylesheet is not loaded.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("mainHeader")
        self._background_color = QColor("#161513")
        self._grid_color = QColor(255, 255, 255, 9)
        self._spine_color = QColor("#FF611E")

    def _set_color_prop(self, attr: str, value: object) -> None:
        color = _qcolor(value)
        if color is not None:
            setattr(self, attr, color)
            self.update()

    def _get_background_color(self) -> QColor:
        return self._background_color

    def _set_background_color(self, value: object) -> None:
        self._set_color_prop("_background_color", value)

    def _get_grid_color(self) -> QColor:
        return self._grid_color

    def _set_grid_color(self, value: object) -> None:
        self._set_color_prop("_grid_color", value)

    def _get_spine_color(self) -> QColor:
        return self._spine_color

    def _set_spine_color(self, value: object) -> None:
        self._set_color_prop("_spine_color", value)

    backgroundColor = Property(
        QColor, _get_background_color, _set_background_color
    )
    gridColor = Property(QColor, _get_grid_color, _set_grid_color)
    spineColor = Property(QColor, _get_spine_color, _set_spine_color)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect()
        width = rect.width()
        height = rect.height()
        painter.fillRect(rect, self._background_color)

        # Hairline diagonal grid: drafting-table texture, barely there.
        painter.setPen(QPen(self._grid_color, 1))
        spacing = 18
        for x in range(-height, width + height, spacing):
            painter.drawLine(x, height, x + height, 0)

        # Brand-orange spine along the bottom edge (rail spine sideways).
        painter.fillRect(QRect(0, height - 3, width, 3), self._spine_color)
        painter.end()
