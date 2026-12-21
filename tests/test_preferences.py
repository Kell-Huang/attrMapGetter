from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QByteArray

    from core import settings
    from ui import preferences

    HAS_QT = True
except Exception:  # noqa: BLE001
    HAS_QT = False


@unittest.skipUnless(HAS_QT, "PySide6 not available")
class UiStateFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_prefs_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "nested" / "ui_state.ini"

    def test_missing_file_returns_defaults_without_creating_it(self) -> None:
        state = preferences.load_ui_state(self.path)
        self.assertEqual(state.out_dir, "")
        self.assertFalse(state.refresh)
        self.assertIsNone(state.group_by_site)
        self.assertFalse(state.rulebox_enabled)
        self.assertFalse(state.rulebox_intermediate)
        self.assertEqual(state.rulebox_attrs, "")
        self.assertEqual(state.rulebox_attr_match, "exact")
        self.assertFalse(state.site_rule_mapping_only)
        self.assertFalse(state.active_only)
        self.assertTrue(state.geometry.isEmpty())
        self.assertTrue(state.splitter_state.isEmpty())
        self.assertFalse(self.path.exists())

    def test_roundtrip_all_fields(self) -> None:
        state = preferences.UiState(
            out_dir=str(self.tmp / "输出 dir"),
            refresh=True,
            group_by_site=False,
            rulebox_enabled=True,
            rulebox_intermediate=True,
            rulebox_attrs="attr_a, 属性_b",
            rulebox_attr_match="broad",
            site_rule_mapping_only=True,
            active_only=True,
            geometry=QByteArray(b"geometry-bytes"),
            splitter_state=QByteArray(b"splitter-bytes"),
        )
        preferences.save_ui_state(state, self.path)
        self.assertTrue(self.path.exists())
        loaded = preferences.load_ui_state(self.path)
        self.assertEqual(loaded.out_dir, state.out_dir)
        self.assertTrue(loaded.refresh)
        self.assertIs(loaded.group_by_site, False)
        self.assertTrue(loaded.rulebox_enabled)
        self.assertTrue(loaded.rulebox_intermediate)
        self.assertEqual(loaded.rulebox_attrs, state.rulebox_attrs)
        self.assertEqual(loaded.rulebox_attr_match, "broad")
        self.assertTrue(loaded.site_rule_mapping_only)
        self.assertTrue(loaded.active_only)
        self.assertEqual(bytes(loaded.geometry), b"geometry-bytes")
        self.assertEqual(bytes(loaded.splitter_state), b"splitter-bytes")

    def test_site_rule_mapping_only_roundtrip_and_unknown_value_default(self) -> None:
        for value in (True, False):
            preferences.save_ui_state(
                preferences.UiState(site_rule_mapping_only=value), self.path
            )
            loaded = preferences.load_ui_state(self.path)
            self.assertIs(loaded.site_rule_mapping_only, value)
        self.path.write_text(
            "[options]\nsite_rule_mapping_only=maybe\n", encoding="utf-8"
        )
        self.assertFalse(
            preferences.load_ui_state(self.path).site_rule_mapping_only
        )

    def test_active_only_roundtrip_and_unknown_value_default(self) -> None:
        for value in (True, False):
            preferences.save_ui_state(
                preferences.UiState(active_only=value), self.path
            )
            loaded = preferences.load_ui_state(self.path)
            self.assertIs(loaded.active_only, value)
        self.path.write_text(
            "[options]\nactive_only=maybe\n", encoding="utf-8"
        )
        self.assertFalse(preferences.load_ui_state(self.path).active_only)

    def test_group_by_site_true_and_false_roundtrip(self) -> None:
        for value in (True, False):
            state = preferences.UiState(group_by_site=value)
            preferences.save_ui_state(state, self.path)
            loaded = preferences.load_ui_state(self.path)
            self.assertIs(loaded.group_by_site, value)

    def test_unknown_values_fall_back_to_defaults(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            "[options]\n"
            "rulebox_attr_match=weird\n"
            "refresh=true\n"
            "group_by_site=false\n"
            "out_dir=C:/out\n",
            encoding="utf-8",
        )
        state = preferences.load_ui_state(self.path)
        self.assertEqual(state.rulebox_attr_match, "exact")
        self.assertTrue(state.refresh)
        self.assertIs(state.group_by_site, False)
        self.assertEqual(state.out_dir, "C:/out")

    def test_corrupt_file_returns_defaults(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"\x00\xff[not ini\n===")
        state = preferences.load_ui_state(self.path)
        self.assertEqual(state, preferences.UiState())

    def test_ui_state_path_uses_settings_entry(self) -> None:
        self.assertEqual(
            preferences.ui_state_path(),
            settings.resolve_path("config/ui_state.ini"),
        )

    def test_ui_state_path_default_when_setting_missing(self) -> None:
        with mock.patch.object(preferences, "section", return_value={}):
            self.assertEqual(
                preferences.ui_state_path(),
                settings.resolve_path("config/ui_state.ini"),
            )


if __name__ == "__main__":
    unittest.main()
