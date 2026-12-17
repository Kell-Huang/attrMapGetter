from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core import models
from core.credentials import CredentialsError, load_credentials, redact_token


class CredentialsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_creds_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _write(self, payload: object, name: str = "credentials.json") -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_valid_credentials_ignores_legacy_host_fields(self) -> None:
        path = self._write(
            {
                "productsup": {
                    "token": " client123:secret456 ",
                    "base_url": "https://api.example.test/",
                    "dataflow_base_url": "https://df.example.test/",
                }
            }
        )
        creds = load_credentials(path)
        self.assertEqual(creds["token"], "client123:secret456")
        self.assertEqual(creds["base_url"], models.DEFAULT_API_BASE_URL)
        self.assertEqual(
            creds["dataflow_base_url"], models.DATAFLOW_BASE_URL
        )

    def test_hosts_always_come_from_settings(self) -> None:
        for block in (
            {"token": "t"},
            {"token": "t", "base_url": None, "dataflow_base_url": ""},
            {"token": "t", "base_url": "  ", "dataflow_base_url": None},
            # Legacy fields with unexpected types are ignored too.
            {"token": "t", "base_url": 5, "dataflow_base_url": []},
        ):
            path = self._write({"productsup": block})
            creds = load_credentials(str(path))
            self.assertEqual(creds["base_url"], models.DEFAULT_API_BASE_URL)
            self.assertEqual(
                creds["dataflow_base_url"], models.DATAFLOW_BASE_URL
            )

    def test_missing_file(self) -> None:
        with self.assertRaises(CredentialsError) as ctx:
            load_credentials(self.tmp / "nope.json")
        self.assertIn("not found", str(ctx.exception))

    def test_invalid_json(self) -> None:
        path = self.tmp / "bad.json"
        path.write_text("{oops", encoding="utf-8")
        with self.assertRaises(CredentialsError):
            load_credentials(path)

    def test_invalid_shapes_and_token_types(self) -> None:
        cases = [
            ["not", "object"],
            {"other": {}},
            {"productsup": "not-object"},
            {"productsup": {}},
            {"productsup": {"token": None}},
            {"productsup": {"token": 123}},
            {"productsup": {"token": "   "}},
        ]
        for payload in cases:
            path = self._write(payload)
            with self.assertRaises(CredentialsError, msg=repr(payload)):
                load_credentials(path)

    def test_redact_token_masks_client_pair(self) -> None:
        redacted = redact_token("failed for abcd1234:efgh5678 now")
        self.assertEqual(redacted, "failed for abcd...5678 now")
        self.assertEqual(redact_token(""), "")
        self.assertEqual(redact_token("short:abc"), "short:abc")


if __name__ == "__main__":
    unittest.main()
