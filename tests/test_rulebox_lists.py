from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from core import rulebox_lists


class _FakeGate:
    def __init__(self) -> None:
        self.calls = 0

    def acquire(self, cancel_event=None) -> bool:
        self.calls += 1
        return True


class _FakeResponse:
    def __init__(
        self,
        payload=None,
        *,
        status_code: int = 200,
        url: str = "https://dataflow.productsup.com/action/get-columns",
        json_error: Exception | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.url = url
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeCookies:
    def __init__(self) -> None:
        self.items: list[tuple[str, str, str, str]] = []

    def set(self, name, value, domain="", path="/"):
        self.items.append((name, value, domain, path))


class _FakeSession:
    def __init__(self, response=None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.cookies = _FakeCookies()
        self.posts: list[tuple[tuple, dict]] = []
        self.closed = False

    def post(self, *args, **kwargs):
        self.posts.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return self.response

    def close(self) -> None:
        self.closed = True


class RuleboxListsCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_rulebox_lists_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )
        rulebox_lists.reset_cache()
        self.addCleanup(rulebox_lists.reset_cache)
        self.cache_dir = self.tmp / "cache" / "rulebox"
        self.path = rulebox_lists.lists_cache_path(self.cache_dir, "355131")

    def test_cache_path_is_under_rulebox_lists_dir(self) -> None:
        self.assertEqual(
            self.path, self.cache_dir / "lists" / "site_355131.json"
        )

    def test_save_load_roundtrip_never_expires(self) -> None:
        mapping = {
            "90156": {"name": "Own_Factory_SKU", "deleted": False},
            "12023": {"name": "Prohibited products", "deleted": True},
        }
        rulebox_lists.save_lists(self.path, "355131", mapping)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            raw[rulebox_lists.CACHE_VERSION_KEY],
            rulebox_lists.CACHE_VERSION,
        )
        self.assertEqual(raw["site_id"], "355131")
        raw["fetched_at"] = 1.0
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        rulebox_lists.reset_cache()
        self.assertEqual(rulebox_lists.load_lists(self.path), mapping)
        self.assertEqual(rulebox_lists.get_cached_lists(self.path), mapping)

    def test_stale_version_or_corrupt_file_is_missing(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(rulebox_lists.load_lists(self.path))
        self.path.write_text(
            json.dumps(
                {
                    rulebox_lists.CACHE_VERSION_KEY: (
                        rulebox_lists.CACHE_VERSION - 1
                    ),
                    "lists": {"1": {"name": "Old"}},
                }
            ),
            encoding="utf-8",
        )
        self.assertIsNone(rulebox_lists.load_lists(self.path))
        rulebox_lists.reset_cache()
        self.assertIsNone(rulebox_lists.get_cached_lists(self.path))

    def test_memory_cache_survives_disk_removal_until_reset(self) -> None:
        mapping = {"1": {"name": "One", "deleted": False}}
        rulebox_lists.save_lists(self.path, "100", mapping)
        self.path.unlink()
        self.assertEqual(rulebox_lists.get_cached_lists(self.path), mapping)
        rulebox_lists.reset_cache()
        self.assertIsNone(rulebox_lists.get_cached_lists(self.path))

    def test_parse_get_columns_shapes(self) -> None:
        self.assertIsNone(rulebox_lists.parse_get_columns(None))
        self.assertIsNone(rulebox_lists.parse_get_columns({}))
        self.assertIsNone(
            rulebox_lists.parse_get_columns({"blacklist": []})
        )
        self.assertEqual(
            rulebox_lists.parse_get_columns({"blacklist": {}}), {}
        )
        payload = {
            "blacklist": {
                "90156": {"name": "Own_Factory_SKU", "deleted": False},
                "12023": {"name": "Prohibited", "deleted": True},
                "3": {"name": "  ", "deleted": False},
                "4": "not-a-dict",
            }
        }
        self.assertEqual(
            rulebox_lists.parse_get_columns(payload),
            {
                "90156": {"name": "Own_Factory_SKU", "deleted": False},
                "12023": {"name": "Prohibited", "deleted": True},
            },
        )

    def test_extract_csrf_token(self) -> None:
        html = (
            '<input type="hidden" name="_token" '
            'value="tok&amp;123">'
        )
        self.assertEqual(rulebox_lists.extract_csrf_token(html), "tok&123")
        reversed_attrs = '<input value="abc123" id="_token" type="hidden">'
        self.assertEqual(
            rulebox_lists.extract_csrf_token(reversed_attrs), "abc123"
        )
        meta = '<meta name="csrf-token" content="meta-token">'
        self.assertEqual(rulebox_lists.extract_csrf_token(meta), "meta-token")
        self.assertEqual(rulebox_lists.extract_csrf_token("<html></html>"), "")


class RuleboxListsFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_rulebox_lists_fetch_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )
        rulebox_lists.reset_cache()
        self.addCleanup(rulebox_lists.reset_cache)
        self.cache_dir = self.tmp / "cache" / "rulebox"
        self.path = rulebox_lists.lists_cache_path(self.cache_dir, "355131")
        self.auth = self.tmp / "pu_auth.json"

    def _fetch(
        self,
        session: _FakeSession,
        gate: _FakeGate | None = None,
        *,
        cookies: tuple[tuple[str, str, str, str], ...] = (),
    ):
        gate = gate or _FakeGate()
        factory = mock.Mock()
        factory.return_value.new_session.return_value = session
        with mock.patch.object(
            rulebox_lists.focus, "SessionFactory", factory
        ), mock.patch.object(rulebox_lists.focus, "GATE", gate):
            result = rulebox_lists.fetch_lists(
                "355131",
                "469128",
                "tok",
                "https://dataflow.productsup.com/index/slimedit/focus",
                self.auth,
                cookies=cookies,
            )
        return result, gate, factory

    def test_fetch_posts_expected_request_and_parses_blacklist(self) -> None:
        session = _FakeSession(
            _FakeResponse(
                {
                    "blacklist": {
                        "90156": {"name": "Own_Factory_SKU", "deleted": False}
                    }
                }
            )
        )
        snapshot = (
            ("PHPSESSID", "rotated-id", "dataflow.productsup.com", "/"),
            ("XSRF-TOKEN", "xsrf", ".productsup.com", "/"),
        )
        result, gate, factory = self._fetch(session, cookies=snapshot)
        self.assertEqual(
            result, {"90156": {"name": "Own_Factory_SKU", "deleted": False}}
        )
        self.assertEqual(gate.calls, 1)
        factory.assert_called_once_with(self.auth)
        self.assertEqual(session.cookies.items, list(snapshot))
        self.assertTrue(session.closed)
        self.assertEqual(len(session.posts), 1)
        args, kwargs = session.posts[0]
        self.assertEqual(
            args[0],
            "https://dataflow.productsup.com/action/get-columns",
        )
        data = kwargs["data"]
        self.assertEqual(data["site_id"], "355131")
        self.assertEqual(data["export"], "469128")
        self.assertEqual(data["mode"], "channel")
        self.assertEqual(data["col_blacklist"], 1)
        headers = kwargs["headers"]
        self.assertEqual(headers["X-CSRF-TOKEN"], "tok")
        self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")
        self.assertIn("/focus", headers["Referer"])

    def test_fetch_failures_warn_and_return_none(self) -> None:
        cases = [
            _FakeSession(error=requests.ConnectionError("boom")),
            _FakeSession(_FakeResponse({}, status_code=500)),
            _FakeSession(
                _FakeResponse(
                    {}, url="https://auth.productsup.com/login"
                )
            ),
            _FakeSession(
                _FakeResponse({"blacklist": {}}, json_error=ValueError("bad"))
            ),
            _FakeSession(_FakeResponse({"other": {}})),
        ]
        for session in cases:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result, _gate, _factory = self._fetch(session)
            self.assertIsNone(result)
            self.assertIn("[WARN] rulebox lists site/355131:", out.getvalue())
            self.assertTrue(session.closed)

    def test_fetch_skips_without_token(self) -> None:
        session = _FakeSession(_FakeResponse({"blacklist": {}}))
        factory = mock.Mock()
        with mock.patch.object(
            rulebox_lists.focus, "SessionFactory", factory
        ):
            result = rulebox_lists.fetch_lists(
                "355131", "469128", "", "ref", self.auth
            )
        self.assertIsNone(result)
        factory.assert_not_called()
        self.assertEqual(session.posts, [])

    def test_ensure_lists_uses_cache_and_only_fetches_when_needed(self) -> None:
        initial = {"1": {"name": "CacheName", "deleted": False}}
        rulebox_lists.save_lists(self.path, "355131", initial)
        with mock.patch.object(
            rulebox_lists, "fetch_lists", side_effect=AssertionError("no fetch")
        ):
            cached = rulebox_lists.ensure_lists(
                self.path,
                "355131",
                channel_id="1",
                token="tok",
                referer_url="ref",
                auth_file=self.auth,
                needed_ids={"1"},
            )
        self.assertEqual(cached, initial)

        refreshed = {"1": {"name": "NewName", "deleted": False}}
        fresh_fetch = mock.Mock(return_value=refreshed)
        with mock.patch.object(rulebox_lists, "fetch_lists", fresh_fetch):
            result = rulebox_lists.ensure_lists(
                self.path,
                "355131",
                channel_id="1",
                token="tok",
                referer_url="ref",
                auth_file=self.auth,
                refresh=True,
                needed_ids={"1"},
            )
        self.assertEqual(result, refreshed)
        self.assertEqual(fresh_fetch.call_count, 1)
        self.assertEqual(
            rulebox_lists.load_lists(self.path), refreshed
        )

    def test_ensure_lists_refreshes_missing_id_once_concurrently(self) -> None:
        initial = {"1": {"name": "One", "deleted": False}}
        rulebox_lists.save_lists(self.path, "355131", initial)
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def fake_fetch(*args, **kwargs):
            calls.append(str(args[0]))
            started.set()
            release.wait(2)
            return {
                "1": {"name": "One", "deleted": False},
                "2": {"name": "Two", "deleted": False},
            }

        results: list[object] = []

        def worker() -> None:
            results.append(
                rulebox_lists.ensure_lists(
                    self.path,
                    "355131",
                    channel_id="1",
                    token="tok",
                    referer_url="ref",
                    auth_file=self.auth,
                    needed_ids={"2"},
                )
            )

        with mock.patch.object(
            rulebox_lists, "fetch_lists", side_effect=fake_fetch
        ):
            first = threading.Thread(target=worker)
            first.start()
            self.assertTrue(started.wait(1))
            second = threading.Thread(target=worker)
            second.start()
            time.sleep(0.05)
            release.set()
            first.join(2)
            second.join(2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 2)
        for item in results:
            self.assertIn("2", item)  # type: ignore[operator]

    def test_ensure_lists_failure_keeps_existing_mapping(self) -> None:
        initial = {"1": {"name": "One", "deleted": False}}
        rulebox_lists.save_lists(self.path, "355131", initial)
        with mock.patch.object(rulebox_lists, "fetch_lists", return_value=None):
            result = rulebox_lists.ensure_lists(
                self.path,
                "355131",
                channel_id="1",
                token="tok",
                referer_url="ref",
                auth_file=self.auth,
                needed_ids={"2"},
            )
        self.assertEqual(result, initial)


if __name__ == "__main__":
    unittest.main()
