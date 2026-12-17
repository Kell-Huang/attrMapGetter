from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import requests

from core import fetcher
from core.models import PipelineOptions, Selection
from tests import make_selection, overview_url_for, write_text


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        text: str = "",
        url: str = "",
        headers: dict | None = None,
    ) -> None:
        self.status_code = status
        self.text = text
        self.url = url
        self.headers = headers or {}

    def close(self) -> None:
        pass


class FakeSession:
    def __init__(self, outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeFactory:
    def __init__(self, session) -> None:
        self.session = session

    def get(self):
        return self.session


VALID_HTML = "<html>source-columns intermediate-columns</html>"


class OverviewUrlTests(unittest.TestCase):
    def test_overview_url(self) -> None:
        sel = make_selection("500")
        self.assertEqual(fetcher.overview_url(sel), overview_url_for(sel))

    def test_overview_url_validation(self) -> None:
        for kwargs in (
            dict(site_id="", channel_id="500", dataflow_url="https://x.test/a"),
            dict(site_id="100", channel_id="", dataflow_url="https://x.test/a"),
            dict(site_id="100", channel_id="500", dataflow_url=""),
            dict(site_id="100", channel_id="500", dataflow_url="not-a-url"),
        ):
            with self.assertRaises(fetcher.FetchError):
                fetcher.overview_url(
                    Selection("p", "P", kwargs["site_id"], "S",
                              kwargs["channel_id"], "C", kwargs["dataflow_url"])
                )


class PacingTests(unittest.TestCase):
    def test_overview_delay_is_randomized_within_configured_range(self) -> None:
        with mock.patch.object(fetcher, "REQUEST_DELAY_MIN", 0.5), \
                mock.patch.object(fetcher, "REQUEST_DELAY_MAX", 1.5):
            values = [fetcher._overview_request_delay() for _ in range(25)]
        self.assertTrue(all(0.5 <= v <= 1.5 for v in values))
        self.assertGreater(len(set(values)), 1)

    def test_overview_delay_handles_zero_range(self) -> None:
        with mock.patch.object(fetcher, "REQUEST_DELAY_MIN", 0.0), \
                mock.patch.object(fetcher, "REQUEST_DELAY_MAX", 0.0):
            self.assertEqual(fetcher._overview_request_delay(), 0.0)


class FetchOneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_fetch_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.sel = make_selection("500")
        self.url = overview_url_for(self.sel)

        patcher = mock.patch.multiple(
            fetcher, REQUEST_DELAY_MIN=0.0, REQUEST_DELAY_MAX=0.0
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fetch(self, session, *, max_retries: int = 0, cancel_event=None) -> Path:
        return fetcher._fetch_one(
            FakeFactory(session),
            self.sel,
            self.tmp / "html" / "slimedit_500.txt",
            max_retries=max_retries,
            retry_backoff=0.0,
            cancel_event=cancel_event,
        )

    def test_success_without_export_columns_is_valid_4_column_page(self) -> None:
        session = FakeSession([FakeResponse(200, VALID_HTML, self.url)])
        out = self._fetch(session)
        self.assertEqual(out.read_text(encoding="utf-8"), VALID_HTML)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][0], "GET")
        self.assertFalse((out.parent / (out.name + ".tmp")).exists())

    def test_success_with_export_columns(self) -> None:
        html = VALID_HTML + " export-columns"
        session = FakeSession([FakeResponse(200, html, self.url)])
        out = self._fetch(session)
        self.assertEqual(out.read_text(encoding="utf-8"), html)

    def test_missing_markers_not_retried(self) -> None:
        html = "<html>source-columns</html>"
        session = FakeSession(
            [FakeResponse(200, html, self.url), FakeResponse(200, VALID_HTML, self.url)]
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session, max_retries=2)
        self.assertEqual(len(session.calls), 1)
        self.assertIn("marker(s) missing", str(ctx.exception))
        self.assertIn("intermediate-columns", str(ctx.exception))
        self.assertNotIn("source-columns", str(ctx.exception))
        self.assertFalse((self.tmp / "html" / "slimedit_500.txt").exists())

    def test_app_shell_hint(self) -> None:
        session = FakeSession(
            [FakeResponse(200, "<app-root>Productsup Platform</app-root>", self.url)]
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session)
        self.assertIn("app shell", str(ctx.exception))
        self.assertNotIn("credentials.json", str(ctx.exception))
        self.assertIn("hosts.dataflow_base_url", str(ctx.exception))
        self.assertIn("config/settings.json", str(ctx.exception))

    def test_login_redirect_host(self) -> None:
        session = FakeSession(
            [FakeResponse(200, VALID_HTML, "https://auth.productsup.com/login")]
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session)
        self.assertIn("session expired", str(ctx.exception))

    def test_login_form_text_detected(self) -> None:
        session = FakeSession(
            [FakeResponse(200, "<div id='kc-form-login'>login</div>", self.url)]
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session)
        self.assertIn("session expired", str(ctx.exception))

    def test_unexpected_html_and_empty_html(self) -> None:
        session = FakeSession(
            [FakeResponse(200, "<html>something</html>", "https://dataflow.productsup.com/other")]
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session)
        self.assertIn("unexpected response page", str(ctx.exception))

        session = FakeSession([FakeResponse(200, "   ", self.url)])
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session)
        self.assertIn("empty", str(ctx.exception))

    def test_http_error_and_retry(self) -> None:
        session = FakeSession(
            [FakeResponse(500, "err", self.url), FakeResponse(500, "err", self.url)]
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session, max_retries=1)
        self.assertEqual(len(session.calls), 2)
        self.assertIn("HTTP 500", str(ctx.exception))

        session = FakeSession(
            [
                FakeResponse(429, "rate", self.url, {"Retry-After": "0"}),
                FakeResponse(200, VALID_HTML, self.url),
            ]
        )
        out = self._fetch(session, max_retries=1)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(out.read_text(encoding="utf-8"), VALID_HTML)

    def test_transport_error_retried(self) -> None:
        session = FakeSession(
            [
                requests.ConnectionError("boom"),
                FakeResponse(200, VALID_HTML, self.url),
            ]
        )
        out = self._fetch(session, max_retries=1)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(out.read_text(encoding="utf-8"), VALID_HTML)

        session = FakeSession([requests.ConnectionError("boom")])
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session, max_retries=0)
        self.assertIn("request failed", str(ctx.exception))

    def test_cancel_before_request(self) -> None:
        event = threading.Event()
        event.set()
        session = FakeSession([FakeResponse(200, VALID_HTML, self.url)])
        with self.assertRaises(fetcher.FetchError) as ctx:
            self._fetch(session, cancel_event=event)
        self.assertIn("cancelled", str(ctx.exception))
        self.assertEqual(session.calls, [])


class FetchManyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_fetch_many_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.opts = PipelineOptions(out_dir=self.tmp)
        self.auth = write_text(
            self.tmp / "auth.json",
            json.dumps({"cookies": [], "user_agent": "ua"}),
        )

    def test_missing_auth_file(self) -> None:
        with self.assertRaises(fetcher.FetchError) as ctx:
            fetcher.fetch_many(
                [make_selection("500")],
                self.opts,
                auth_file=self.tmp / "missing.json",
            )
        self.assertIn("not found", str(ctx.exception))

    def test_duplicate_channel_id_rejected(self) -> None:
        with self.assertRaises(fetcher.FetchError) as ctx:
            fetcher.fetch_many(
                [make_selection("500"), make_selection("500")],
                self.opts,
                auth_file=self.auth,
            )
        self.assertIn("duplicate channel_id", str(ctx.exception))

    def test_empty_channel_id_rejected(self) -> None:
        sel = Selection(
            "p", "P", "100", "S", "", "C",
            "https://dataflow.productsup.com/data-flow/site/100/export/x",
        )
        with self.assertRaises(fetcher.FetchError) as ctx:
            fetcher.fetch_many([sel], self.opts, auth_file=self.auth)
        self.assertIn("empty channel_id", str(ctx.exception))

    def test_cached_html_skips_network(self) -> None:
        sel = make_selection("500")
        cached = write_text(self.opts.html_dir / "slimedit_500.txt", "cached")
        progress = []

        def on_progress(done, total, selection, status):
            progress.append((done, total, selection.channel_id, status))

        with mock.patch.object(
            fetcher, "_fetch_one", side_effect=AssertionError("should not fetch")
        ):
            result = fetcher.fetch_many(
                [sel], self.opts, auth_file=self.auth, on_progress=on_progress
            )
        self.assertEqual(result, {"500": cached})
        self.assertEqual(progress, [(1, 1, "500", "cached")])


if __name__ == "__main__":
    unittest.main()
