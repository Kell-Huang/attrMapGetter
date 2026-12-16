from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path

from core import secret_store
from core import settings


class SavedLoginPathTests(unittest.TestCase):
    def test_saved_login_path_resolves_to_project_root(self) -> None:
        expected = settings.resolve_path(
            settings.section("paths")["saved_login_file"]
        )
        self.assertEqual(secret_store.saved_login_path(), expected)
        self.assertEqual(expected, settings.PROJECT_ROOT / "config" / "saved_login.json")

    def test_missing_file_returns_none_and_not_exists(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_secret_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        missing = tmp / "saved.json"
        self.assertIsNone(secret_store.load_saved_login(missing))
        self.assertFalse(secret_store.saved_login_exists(missing))
        secret_store.clear_saved_login(missing)

    def test_unsupported_platform_raises_instead_of_weak_fallback(self) -> None:
        if secret_store.is_supported():
            self.skipTest("running on Windows where DPAPI is supported")
        tmp = Path(tempfile.mkdtemp(prefix="amg_secret_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.save_saved_login("a@b.test", "pw", tmp / "saved.json")


@unittest.skipUnless(secret_store.is_supported(), "Windows DPAPI only")
class DpapiSecretStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_dpapi_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.path = self.tmp / "saved_login.json"

    def test_roundtrip_encrypts_and_hides_plaintext(self) -> None:
        saved = secret_store.save_saved_login(
            "user@example.com", "s3cret-pass!", self.path
        )
        self.assertEqual(saved, self.path)
        self.assertTrue(self.path.exists())
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("user@example.com", raw)
        self.assertNotIn("s3cret-pass!", raw)
        record = json.loads(raw)
        self.assertEqual(record["protection"], "windows-dpapi")
        self.assertEqual(record["version"], 1)
        self.assertTrue(record["blob"])
        self.assertTrue(secret_store.saved_login_exists(self.path))
        self.assertEqual(
            secret_store.load_saved_login(self.path),
            ("user@example.com", "s3cret-pass!"),
        )
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

    def test_tampered_blob_raises(self) -> None:
        secret_store.save_saved_login("user@example.com", "pw", self.path)
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["blob"] = base64.b64encode(b"tampered-ciphertext").decode("ascii")
        self.path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.load_saved_login(self.path)

    def test_invalid_format_fields_raise(self) -> None:
        secret_store.save_saved_login("user@example.com", "pw", self.path)
        base = json.loads(self.path.read_text(encoding="utf-8"))

        bad_protection = dict(base, protection="plaintext")
        self.path.write_text(json.dumps(bad_protection), encoding="utf-8")
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.load_saved_login(self.path)

        bad_version = dict(base, version=99)
        self.path.write_text(json.dumps(bad_version), encoding="utf-8")
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.load_saved_login(self.path)

        bad_blob = dict(base, blob="%%%not-base64%%%")
        self.path.write_text(json.dumps(bad_blob), encoding="utf-8")
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.load_saved_login(self.path)

        self.path.write_text("not json", encoding="utf-8")
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.load_saved_login(self.path)

    def test_save_validation(self) -> None:
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.save_saved_login("", "pw", self.path)
        with self.assertRaises(secret_store.SecretStoreError):
            secret_store.save_saved_login("a@b.test", "", self.path)
        self.assertFalse(self.path.exists())

    def test_clear_removes_file(self) -> None:
        secret_store.save_saved_login("user@example.com", "pw", self.path)
        secret_store.clear_saved_login(self.path)
        self.assertFalse(self.path.exists())
        self.assertIsNone(secret_store.load_saved_login(self.path))


if __name__ == "__main__":
    unittest.main()
