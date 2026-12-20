from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import settings


def _minimal_config() -> dict:
    return {
        "hosts": {},
        "endpoints": {},
        "http": {},
        "paths": {},
        "login": {},
        "validation": {},
        "report": {},
    }


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_settings_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _write(self, payload: object) -> Path:
        path = self.tmp / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_load_valid_settings(self) -> None:
        path = self._write(_minimal_config())
        loaded = settings.load_settings(path)
        self.assertIsInstance(loaded, dict)
        self.assertEqual(set(loaded), set(_minimal_config()))

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(settings.SettingsError) as ctx:
            settings.load_settings(self.tmp / "missing.json")
        self.assertIn("not found", str(ctx.exception))

    def test_invalid_json_raises(self) -> None:
        path = self.tmp / "bad.json"
        path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(settings.SettingsError) as ctx:
            settings.load_settings(path)
        self.assertIn("Invalid JSON", str(ctx.exception))

    def test_non_object_root_raises(self) -> None:
        path = self._write(["hosts"])
        with self.assertRaises(settings.SettingsError) as ctx:
            settings.load_settings(path)
        self.assertIn("JSON object", str(ctx.exception))

    def test_missing_sections_listed(self) -> None:
        payload = {"hosts": {}}
        path = self._write(payload)
        with self.assertRaises(settings.SettingsError) as ctx:
            settings.load_settings(path)
        message = str(ctx.exception)
        self.assertIn("endpoints", message)
        self.assertIn("paths", message)
        self.assertIn("report", message)

    def test_section_returns_block_and_rejects_unknown(self) -> None:
        with mock.patch.object(
            settings, "get_settings", return_value={"hosts": {"api": "x"}}
        ):
            self.assertEqual(settings.section("hosts"), {"api": "x"})
            with self.assertRaises(settings.SettingsError):
                settings.section("missing")

    def test_resolve_path_uses_project_root_for_relative_paths(self) -> None:
        self.assertEqual(
            settings.resolve_path("output"),
            settings.PROJECT_ROOT / "output",
        )
        self.assertEqual(
            settings.resolve_path(Path("config") / "saved_login.json"),
            settings.PROJECT_ROOT / "config" / "saved_login.json",
        )

    def test_resolve_path_keeps_absolute_paths(self) -> None:
        absolute = Path(self.tmp) / "abs"
        self.assertEqual(settings.resolve_path(absolute), absolute)
        self.assertEqual(settings.resolve_path(str(absolute)), absolute)

    def test_env_override_is_used_by_settings_path_and_reload(self) -> None:
        custom = self._write(_minimal_config())
        old = os.environ.get(settings.ENV_VAR)
        os.environ[settings.ENV_VAR] = str(custom)
        try:
            self.assertEqual(settings.settings_path(), custom)
            loaded = settings.reload_settings()
            self.assertEqual(loaded, _minimal_config())
        finally:
            if old is None:
                os.environ.pop(settings.ENV_VAR, None)
            else:
                os.environ[settings.ENV_VAR] = old
            settings.reload_settings()

    def test_environment_is_independent_of_cwd(self) -> None:
        old_cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            self.assertEqual(
                settings.settings_path(), settings.DEFAULT_SETTINGS_PATH
            )
            self.assertEqual(
                settings.resolve_path("pu_auth.json"),
                settings.PROJECT_ROOT / "pu_auth.json",
            )
        finally:
            os.chdir(old_cwd)

    def test_settings_diff_reports_nested_added_removed_and_changed_keys(self) -> None:
        old = {"a": {"b": 1, "c": 2}, "x": 1, "y": 2}
        new = {"a": {"b": 1, "c": 3, "d": 4}, "x": 1}
        self.assertEqual(
            settings.settings_diff(old, new),
            ["a.c", "a.d", "y"],
        )
        self.assertEqual(settings.settings_diff(old, old), [])

    def test_reload_failure_keeps_previous_cached_settings(self) -> None:
        before = settings.get_settings()
        bad = self.tmp / "broken.json"
        bad.write_text("{oops", encoding="utf-8")
        old_env = os.environ.get(settings.ENV_VAR)
        os.environ[settings.ENV_VAR] = str(bad)
        try:
            with self.assertRaises(settings.SettingsError):
                settings.reload_settings()
            self.assertIs(settings.get_settings(), before)
        finally:
            if old_env is None:
                os.environ.pop(settings.ENV_VAR, None)
            else:
                os.environ[settings.ENV_VAR] = old_env
            settings.reload_settings()

    def test_project_settings_has_required_keys(self) -> None:
        data = settings.load_settings()
        self.assertIn("hosts", data)
        self.assertIn("dataflow_base_url", data["hosts"])
        self.assertIn("page_markers", data["validation"])
        self.assertEqual(
            data["validation"]["page_markers"],
            ["source-columns", "intermediate-columns"],
        )
        self.assertNotIn("export_marker", data["validation"])
        self.assertIn("focus_workers", data["http"])
        self.assertEqual(data["http"]["focus_workers"], 10)
        self.assertIn("focus_max_interval", data["http"])
        self.assertIn("focus_batch_pause_every", data["http"])
        self.assertIn("overview_request_delay_min", data["http"])
        self.assertIn("overview_request_delay_max", data["http"])
        self.assertIn("jitter", data["http"]["retry"])
        self.assertIn("rulebox_channel_workers", data["http"])
        self.assertIn("rulebox_summary_prefix", data["report"])
        self.assertIn("write_workers", data["report"])
        self.assertIn("group_by_site", data["report"])
        self.assertTrue(data["report"]["group_by_site"])
        lists = data["report"]["rulebox_lists"]
        self.assertEqual(lists["sheet_name"], "Rulebox Lists")
        self.assertEqual(
            lists["param_names"], ["search", "input", "search_values"]
        )
        self.assertEqual(lists["min_values"], 100)
        self.assertEqual(lists["min_chars"], 5000)
        self.assertEqual(lists["preview_values"], 10)
        self.assertEqual(lists["preview_max_chars"], 500)


if __name__ == "__main__":
    unittest.main()
