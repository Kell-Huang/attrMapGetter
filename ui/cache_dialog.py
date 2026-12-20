"""Modal Cache manager dialog: inspect and clear cached data under out_dir."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from core.cache import (
    CACHE_CATEGORIES,
    CacheStats,
    all_cache_stats,
    cache_path,
    clear_caches,
    format_size,
)

from .theme import (
    _app_icon,
    _open_local_folder,
    _question,
    _set_tracking,
    _warning,
)
from .widgets import _make_flat_button, _make_secondary_button


class CacheManagerDialog(QDialog):
    """Shows cache categories with file counts/sizes and clears the selected ones.

    ``is_busy`` returns True while a pipeline (or login) is running; the
    Clear button is disabled then because deleting cache files that a
    running worker may still read/write is unsafe.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        out_dir: Path | str = "output",
        *,
        is_busy: Callable[[], bool] | None = None,
        on_cleared: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._out_dir = Path(out_dir)
        self._is_busy = is_busy or (lambda: False)
        self._on_cleared = on_cleared
        self._stats: list[CacheStats] = []
        self._checks: dict[str, QCheckBox] = {}
        self._file_labels: dict[str, QLabel] = {}
        self._size_labels: dict[str, QLabel] = {}

        self.setObjectName("cacheDialog")
        self.setWindowTitle("Cache manager")
        self.setWindowIcon(_app_icon())
        self.setModal(True)
        self._build_ui()
        self.refresh_stats()
        self._apply_minimum_size()

    # -- UI ------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)

        title = QLabel("Cache manager", self)
        title.setObjectName("cacheTitle")
        layout.addWidget(title)

        self._path_label = QLabel(
            f"Cached data under: {self._out_dir}", self
        )
        self._path_label.setObjectName("cachePath")
        self._path_label.setWordWrap(True)
        self._path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self._path_label)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        headers = (
            (0, "CACHE"),
            (1, "FILES"),
            (2, "SIZE"),
        )
        for column, text in headers:
            label = QLabel(text, self)
            label.setObjectName("cacheColumnHeader")
            _set_tracking(label, 1.0)
            if column > 0:
                label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(label, 0, column)

        for row, category in enumerate(CACHE_CATEGORIES, start=1):
            check = QCheckBox(category.label, self)
            check.setChecked(True)
            check.setToolTip(
                f"{category.description}\n{cache_path(self._out_dir, category.key)}"
            )
            check.toggled.connect(self._update_clear_enabled)
            files_label = QLabel("0", self)
            files_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            size_label = QLabel("0 B", self)
            size_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            size_label.setMinimumWidth(80)
            grid.addWidget(check, row, 0)
            grid.addWidget(files_label, row, 1)
            grid.addWidget(size_label, row, 2)
            self._checks[category.key] = check
            self._file_labels[category.key] = files_label
            self._size_labels[category.key] = size_label

        layout.addLayout(grid)

        self._summary_label = QLabel("", self)
        self._summary_label.setObjectName("cacheSummary")
        layout.addWidget(self._summary_label)

        self._status_label = QLabel("", self)
        self._status_label.setObjectName("hintLabel")
        self._status_label.setWordWrap(True)
        self._status_label.hide()
        layout.addWidget(self._status_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self._refresh_button = _make_flat_button("Refresh")
        self._refresh_button.setToolTip("Re-read file counts and sizes.")
        self._refresh_button.clicked.connect(self._on_refresh_clicked)
        self._open_button = _make_flat_button("Open output folder")
        self._open_button.clicked.connect(self._on_open_folder_clicked)
        self._clear_button = _make_secondary_button("Clear selected ...")
        self._clear_button.clicked.connect(self._on_clear_clicked)
        # A little horizontal slack so the label never clips under larger
        # font metrics (the dialog also sizes itself to fit the row).
        self._clear_button.setMinimumWidth(
            self._clear_button.sizeHint().width() + 16
        )
        self._close_button = _make_secondary_button("Close")
        self._close_button.clicked.connect(self.accept)
        buttons.addWidget(self._refresh_button)
        buttons.addWidget(self._open_button)
        buttons.addStretch(1)
        buttons.addWidget(self._clear_button)
        buttons.addWidget(self._close_button)
        layout.addLayout(buttons)

    # -- state ---------------------------------------------------------

    def _apply_minimum_size(self) -> None:
        """Keep the dialog wide enough that button labels cannot clip."""
        self.setMinimumWidth(
            max(620, self.minimumSizeHint().width() + 16)
        )

    def selected_keys(self) -> list[str]:
        return [
            category.key
            for category in CACHE_CATEGORIES
            if self._checks[category.key].isChecked()
        ]

    def _update_clear_enabled(self) -> None:
        keys = self.selected_keys()
        busy = bool(self._is_busy())
        self._clear_button.setEnabled(bool(keys) and not busy)
        if busy:
            tip = (
                "A task is running. Wait for it to finish (or cancel it) "
                "before clearing caches."
            )
        elif not keys:
            tip = "Select at least one cache category to clear."
        else:
            tip = "Delete the files of the selected cache categories."
        self._clear_button.setToolTip(tip)

    def refresh_stats(self) -> None:
        """Re-measure the cache directories and update the labels."""
        self._stats = all_cache_stats(self._out_dir)
        by_key = {stat.key: stat for stat in self._stats}
        for category in CACHE_CATEGORIES:
            stat = by_key[category.key]
            self._file_labels[category.key].setText(str(stat.files))
            self._size_labels[category.key].setText(format_size(stat.bytes))
        total_files = sum(stat.files for stat in self._stats)
        total_bytes = sum(stat.bytes for stat in self._stats)
        if total_files:
            self._summary_label.setText(
                f"Total: {total_files} file(s), {format_size(total_bytes)}"
            )
        else:
            self._summary_label.setText(
                "No cache files in this output folder."
            )
        self._update_clear_enabled()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.refresh_stats()

    # -- actions -------------------------------------------------------

    def _on_refresh_clicked(self) -> None:
        self.refresh_stats()

    def _on_open_folder_clicked(self) -> None:
        if not self._out_dir.is_dir():
            _warning(
                self,
                "Output folder not found",
                f"The output folder does not exist yet:\n{self._out_dir}",
            )
            return
        if not _open_local_folder(self._out_dir):
            _warning(
                self,
                "Could not open output folder",
                "The system file manager could not open:\n"
                f"{self._out_dir}",
            )

    def _on_clear_clicked(self) -> None:
        if self._is_busy():
            self.refresh_stats()
            _warning(
                self,
                "Cannot clear caches",
                "A task is running. Wait for it to finish (or cancel it) "
                "before clearing cached files.",
            )
            return
        keys = self.selected_keys()
        if not keys:
            return
        by_key = {stat.key: stat for stat in self._stats}
        lines = ["Delete the cached files of:"]
        total_files = 0
        total_bytes = 0
        for key in keys:
            stat = by_key.get(key)
            if stat is None:
                continue
            lines.append(
                f"  - {stat.label}: {stat.files} file(s), "
                f"{format_size(stat.bytes)}"
            )
            total_files += stat.files
            total_bytes += stat.bytes
        lines.append("")
        lines.append(
            f"Total: {total_files} file(s), {format_size(total_bytes)}.\n\n"
            "The next run re-fetches this data from Productsup. "
            "Reports are not affected."
        )
        answer = _question(
            self,
            "Clear caches",
            "\n".join(lines),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        results = clear_caches(self._out_dir, keys)
        removed_files = sum(result.files for result in results)
        removed_bytes = sum(result.bytes for result in results)
        errors = [
            f"{result.label}: {message}"
            for result in results
            for message in result.errors
        ]
        if removed_files or removed_bytes:
            message = (
                f"Cleared {removed_files} file(s) "
                f"({format_size(removed_bytes)})."
            )
        else:
            message = "Nothing to clear; the selected caches were already empty."
        if errors:
            message += (
                f" {len(errors)} item(s) could not be removed."
            )
        self._status_label.setText(message)
        self._status_label.show()
        self.refresh_stats()
        if errors:
            shown = errors[:10]
            if len(errors) > len(shown):
                shown.append(f"… (+{len(errors) - len(shown)} more)")
            _warning(
                self,
                "Some cache files could not be removed",
                "\n".join(shown),
            )
        if self._on_cleared is not None:
            self._on_cleared(message)
