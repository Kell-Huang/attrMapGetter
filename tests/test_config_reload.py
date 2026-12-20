from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from core import api, fetcher, focus, http_retry, login, models, parser, reporter
from core import session, settings


class ConfigReloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_reload_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )
        self._old_env = os.environ.get(settings.ENV_VAR)
        self.addCleanup(self._restore_environment)

    def _restore_environment(self) -> None:
        if self._old_env is None:
            os.environ.pop(settings.ENV_VAR, None)
        else:
            os.environ[settings.ENV_VAR] = self._old_env
        try:
            settings.reload_settings()
        except Exception:  # noqa: BLE001 - best-effort test cleanup
            pass

    def _write_config(self, data: dict, name: str = "settings.json") -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _changed_config(self) -> dict:
        data = copy.deepcopy(settings.load_settings())
        data["hosts"]["api_base_url"] = "https://api.example.test"
        data["hosts"]["dataflow_base_url"] = "https://df.example.test"
        data["hosts"]["auth_host"] = "auth.example.test"
        data["hosts"]["cookie_domain_suffix"] = "example.test"
        data["hosts"]["referer"] = "https://ref.example.test/"
        data["endpoints"]["api_projects"] = "/custom/projects"
        data["endpoints"]["login_default_url"] = "https://df.example.test/login"
        data["endpoints"]["focus_intermediate"] = "/custom/inter/{attr}"
        data["endpoints"]["focus_export"] = "/custom/exp/{field}"
        data["http"]["request_timeout"] = 45
        data["http"]["overview_workers"] = 2
        data["http"]["focus_workers"] = 3
        data["http"]["focus_min_interval"] = 0.2
        data["http"]["focus_max_interval"] = 0.9
        data["http"]["focus_batch_pause_every"] = 12
        data["http"]["focus_batch_pause_min"] = 0.5
        data["http"]["focus_batch_pause_max"] = 1.5
        data["http"]["focus_max_requests_per_minute"] = 60
        data["http"]["focus_max_retries"] = 4
        data["http"]["user_agent"] = "ChangedUA/1.0"
        data["http"]["api_timeout"] = [3, 20]
        data["http"]["pipeline"]["parse_workers"] = 1
        data["http"]["pipeline"]["max_retries"] = 4
        data["http"]["pipeline"]["retry_wait"] = 0.5
        data["http"]["retry"]["retries"] = 5
        data["http"]["retry"]["backoff"] = 0.25
        data["http"]["retry"]["max_retry_delay"] = 9.0
        data["http"]["retry"]["statuses"] = [429, 500]
        data["paths"]["out_dir"] = str(self.tmp / "new_output")
        data["paths"]["auth_file"] = "custom_auth.json"
        data["paths"]["login_debug_file"] = "custom_debug.html"
        data["login"]["max_steps"] = 9
        data["login"]["session_warn_minutes"] = 5
        data["validation"]["page_markers"] = [
            "source-columns",
            "intermediate-columns",
            "extra-marker",
        ]
        data["report"]["errors_filename"] = "_errs.xlsx"
        data["report"]["timestamp_format"] = "%Y"
        data["report"]["write_workers"] = 2
        data["report"]["group_by_site"] = False
        data["report"]["rulebox_lists"]["min_values"] = 7
        return data

    def _install(self, data: dict) -> dict:
        path = self._write_config(data)
        os.environ[settings.ENV_VAR] = str(path)
        return settings.reload_settings()

    def test_reload_updates_all_registered_modules_and_option_defaults(self) -> None:
        old_gate = focus.GATE
        data = self._changed_config()
        self._install(data)

        # models / dynamic helpers
        self.assertEqual(models.api_base_url(), "https://api.example.test")
        self.assertEqual(models.dataflow_base_url(), "https://df.example.test")
        self.assertEqual(
            models.default_auth_file(),
            settings.resolve_path("custom_auth.json"),
        )
        self.assertEqual(
            models.DEFAULT_AUTH_FILE,
            settings.resolve_path("custom_auth.json"),
        )
        opts = models.PipelineOptions()
        self.assertEqual(opts.out_dir, self.tmp / "new_output")
        self.assertEqual(opts.parse_workers, 1)
        self.assertEqual(opts.max_retries, 4)
        self.assertAlmostEqual(opts.retry_wait, 0.5)
        self.assertFalse(opts.group_by_site)

        # http_retry
        self.assertEqual(http_retry.DEFAULT_RETRIES, 5)
        self.assertAlmostEqual(http_retry.DEFAULT_BACKOFF, 0.25)
        self.assertEqual(http_retry.MAX_RETRY_DELAY, 9.0)
        self.assertEqual(http_retry.RETRY_STATUSES, frozenset({429, 500}))

        # api
        self.assertEqual(api.API_PROJECTS, "/custom/projects")
        self.assertEqual(api.API_TIMEOUT, (3, 20))
        client = api.PuApiClient("token", "https://api.example.test")
        self.assertEqual(client._timeout, (3, 20))
        self.assertEqual(client._retries, 5)
        self.assertAlmostEqual(client._backoff, 0.25)

        # fetcher
        self.assertEqual(fetcher.MAX_CONCURRENT_WORKERS, 2)
        self.assertEqual(fetcher.REQUEST_TIMEOUT, 45.0)
        self.assertEqual(fetcher.AUTH_HOST, "auth.example.test")

        # focus
        self.assertEqual(focus.WORKERS, 3)
        self.assertEqual(focus.FOCUS_HOST, "https://df.example.test")
        self.assertEqual(
            focus.FOCUS_INTERMEDIATE,
            "https://df.example.test/custom/inter/{attr}",
        )
        self.assertEqual(
            focus.FOCUS_EXPORT,
            "https://df.example.test/custom/exp/{field}",
        )
        self.assertEqual(focus.AUTH_HOST, "auth.example.test")
        self.assertEqual(focus.REFERER, "https://ref.example.test/")
        self.assertEqual(focus.DEFAULT_USER_AGENT, "ChangedUA/1.0")
        self.assertEqual(focus.MIN_REQUEST_INTERVAL, 0.2)
        self.assertEqual(focus.MAX_REQUEST_INTERVAL, 0.9)
        self.assertEqual(focus.BATCH_PAUSE_EVERY, 12)
        self.assertEqual(focus.BATCH_PAUSE_MIN, 0.5)
        self.assertEqual(focus.BATCH_PAUSE_MAX, 1.5)
        self.assertEqual(focus.MAX_REQUESTS_PER_MINUTE, 60.0)
        self.assertEqual(focus.REQUEST_TIMEOUT, 45.0)
        self.assertEqual(focus.MAX_RETRIES, 4)
        self.assertAlmostEqual(focus.RETRY_BACKOFF, 0.25)
        self.assertEqual(focus.MAX_RETRY_DELAY, 9.0)
        self.assertEqual(focus.RETRY_STATUSES, frozenset({429, 500}))
        self.assertIsNot(focus.GATE, old_gate)
        self.assertEqual(focus.GATE.min_interval, 0.2)

        # parser
        self.assertIn("extra-marker", parser._REQUIRED_MARKERS)

        # reporter
        self.assertEqual(reporter.ERRORS_FILENAME, "_errs.xlsx")
        self.assertEqual(reporter.TIMESTAMP_FORMAT, "%Y")
        self.assertEqual(reporter._list_config().min_values, 7)
        self.assertEqual(reporter._resolve_write_workers(None, 10), 2)

        # login + session
        self.assertEqual(login.AUTH_HOST, "auth.example.test")
        self.assertEqual(login.COOKIE_DOMAIN_SUFFIX, "example.test")
        self.assertEqual(login.DEFAULT_URL, "https://df.example.test/login")
        self.assertEqual(login.MAX_STEPS, 9)
        self.assertEqual(
            login.AUTH_FILE, settings.resolve_path("custom_auth.json")
        )
        self.assertEqual(
            login.DEBUG_FILE, settings.resolve_path("custom_debug.html")
        )
        self.assertEqual(login.REQUEST_TIMEOUT, 45.0)
        flow = login.LoginFlow()
        self.assertEqual(flow.url, "https://df.example.test/login")
        self.assertEqual(flow.out, settings.resolve_path("custom_auth.json"))
        self.assertEqual(
            flow.debug_file, settings.resolve_path("custom_debug.html")
        )
        self.assertEqual(flow.timeout, 45.0)
        self.assertEqual(flow.retries, 5)
        self.assertAlmostEqual(flow.backoff, 0.25)
        self.assertEqual(session.session_warn_minutes(), 5)
        self.assertFalse(session.session_exists())

    def test_minimal_sections_keep_current_runtime_values(self) -> None:
        before = (
            focus.WORKERS,
            models.DEFAULT_AUTH_FILE,
            reporter.ERRORS_FILENAME,
            http_retry.DEFAULT_RETRIES,
            login.MAX_STEPS,
        )
        minimal = {
            "hosts": {},
            "endpoints": {},
            "http": {},
            "paths": {},
            "login": {},
            "validation": {},
            "report": {},
        }
        self._install(minimal)
        self.assertEqual(
            (
                focus.WORKERS,
                models.DEFAULT_AUTH_FILE,
                reporter.ERRORS_FILENAME,
                http_retry.DEFAULT_RETRIES,
                login.MAX_STEPS,
            ),
            before,
        )

    def test_invalid_value_rolls_back_to_previous_settings(self) -> None:
        data = self._changed_config()
        self._install(data)
        self.assertEqual(focus.WORKERS, 3)
        before = settings.get_settings()

        bad = copy.deepcopy(data)
        bad["http"]["focus_workers"] = "many"
        path = self._write_config(bad, "bad_values.json")
        os.environ[settings.ENV_VAR] = str(path)
        with self.assertRaises(settings.SettingsError) as ctx:
            settings.reload_settings()
        self.assertIn("Invalid settings values", str(ctx.exception))
        self.assertIs(settings.get_settings(), before)
        self.assertEqual(focus.WORKERS, 3)
        self.assertEqual(fetcher.MAX_CONCURRENT_WORKERS, 2)
        self.assertEqual(models.PipelineOptions().parse_workers, 1)
        self.assertEqual(login.MAX_STEPS, 9)

    def test_invalid_json_keeps_previous_settings(self) -> None:
        before = settings.get_settings()
        bad_path = self.tmp / "broken.json"
        bad_path.write_text("{not-json", encoding="utf-8")
        os.environ[settings.ENV_VAR] = str(bad_path)
        with self.assertRaises(settings.SettingsError):
            settings.reload_settings()
        self.assertIs(settings.get_settings(), before)


if __name__ == "__main__":
    unittest.main()
