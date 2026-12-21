from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import session


class SessionExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_session_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.auth = self.tmp / "pu_auth.json"

    def _write(self, cookies: list[dict]) -> None:
        self.auth.write_text(
            json.dumps({"cookies": cookies, "origins": []}),
            encoding="utf-8",
        )

    def test_missing_or_invalid_file_has_no_expiry(self) -> None:
        self.assertIsNone(session.session_expiry(self.auth))
        self.assertIsNone(session.session_remaining_minutes(self.auth))
        self.auth.write_text("{bad", encoding="utf-8")
        self.assertIsNone(session.session_expiry(self.auth))
        self._write([])
        self.assertIsNone(session.session_expiry(self.auth))

    def test_earliest_dataflow_cookie_wins_and_auth_cookies_are_ignored(
        self,
    ) -> None:
        now = 1_800_000_000.0
        self._write(
            [
                {
                    "name": "PHPSESSID",
                    "domain": ".productsup.com",
                    "expires": now + 600,
                },
                {
                    "name": "OTHER",
                    "domain": "dataflow.productsup.com",
                    "expires": now + 300,
                },
                {
                    "name": "KEYCLOAK",
                    "domain": "auth.productsup.com",
                    "expires": now + 10,
                },
                {
                    "name": "SESSION",
                    "domain": ".productsup.com",
                    "expires": -1,
                },
                {
                    "name": "LONG",
                    "domain": ".productsup.com",
                    "expires": now + 9999,
                },
            ]
        )
        self.assertEqual(session.session_expiry(self.auth), now + 300)
        self.assertEqual(
            session.session_remaining_minutes(self.auth, now=now), 5
        )
        self.assertEqual(
            session.session_remaining_minutes(self.auth, now=now + 360), -1
        )

    def test_session_cookies_only_have_no_expiry(self) -> None:
        self._write(
            [{"name": "S", "domain": ".productsup.com", "expires": -1}]
        )
        self.assertIsNone(session.session_expiry(self.auth))

    def test_expired_cookie_is_reported_as_negative_minutes(self) -> None:
        now = time.time()
        self._write(
            [
                {
                    "name": "PHPSESSID",
                    "domain": ".productsup.com",
                    "expires": now - 600,
                }
            ]
        )
        remaining = session.session_remaining_minutes(self.auth, now=now)
        self.assertIsNotNone(remaining)
        self.assertLess(remaining, 0)

    def test_bad_cookie_shapes_are_ignored(self) -> None:
        self._write(
            [
                "not-a-dict",
                {"name": "BOOL", "domain": ".productsup.com", "expires": True},
                {"name": "STR", "domain": ".productsup.com", "expires": "x"},
                {"name": "ZERO", "domain": ".productsup.com", "expires": 0},
                {"name": "OK", "domain": ".productsup.com", "expires": 123},
            ]
        )
        self.assertEqual(session.session_expiry(self.auth), 123.0)

    def test_format_remaining(self) -> None:
        self.assertEqual(session.format_remaining(5), "expires in 5 min")
        self.assertEqual(session.format_remaining(0), "expires in 0 min")
        self.assertEqual(session.format_remaining(59), "expires in 59 min")
        self.assertEqual(session.format_remaining(161), "expires in 2h 41m")
        self.assertEqual(session.format_remaining(-1), "expired 1 min ago")
        self.assertEqual(session.format_remaining(-125), "expired 2h 5m ago")

    def test_is_auth_failure_message_matches_server_auth_failures(self) -> None:
        for message in (
            "HTTP 401",
            "HTTP 403 forbidden",
            "Unauthorized",
            "ERROR: session expired (login redirect)",
            "[WARN] rulebox export/sku: session expired (login redirect)",
            "login redirect",
        ):
            self.assertTrue(session.is_auth_failure_message(message), message)
        for message in (
            "",
            None,
            "HTTP 500 from overview",
            "timeout",
            "parse failed: bad row 4010",
            "1 cell(s) truncated (max 401 chars omitted)",
            "[WARN] rulebox export/401: no boxes parsed",
        ):
            self.assertFalse(session.is_auth_failure_message(message), message)


if __name__ == "__main__":
    unittest.main()
