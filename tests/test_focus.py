from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from core import focus


class FocusHelpersTests(unittest.TestCase):
    def test_focus_url(self) -> None:
        url = focus.focus_url("100", "500", focus.STAGE_INTERMEDIATE, "Attr A")
        self.assertTrue(url.startswith(focus.FOCUS_HOST))
        self.assertIn("/site/100/channel/500/if/Attr%20A/focus/intermediate", url)

        url = focus.focus_url("100", "500", focus.STAGE_EXPORT, "c:12")
        self.assertIn("/site/100/channel/500/ef/c%3A12/focus/export", url)

        with self.assertRaises(ValueError):
            focus.focus_url("100", "500", "unknown", "x")

    def test_export_field_ids(self) -> None:
        html = (
            '<a href="/index/slimedit/site/100/channel/500/ef/c%3A1/focus/export"'
            ' title="First &amp; Attr">a</a>'
            '<a href="/index/slimedit/site/100/channel/500/ef/c%3A2/focus/export"'
            ' title="First &amp; Attr">duplicate</a>'
            '<a href="/index/slimedit/site/100/channel/500/ef/c%3A3/focus/export"'
            ' title="Second">b</a>'
        )
        self.assertEqual(
            focus.export_field_ids(html),
            {"First & Attr": "c%3A1", "Second": "c%3A3"},
        )
        self.assertEqual(focus.export_field_ids(""), {})

    def test_focus_page_ok(self) -> None:
        target = focus.FocusTarget("export", "Attr", "c:1")
        self.assertTrue(focus.FocusPage(target, html="<html></html>").ok)
        self.assertFalse(focus.FocusPage(target, html="<html></html>", error="x").ok)
        self.assertFalse(focus.FocusPage(target).ok)

    def test_session_factory_requires_existing_auth_file(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        with self.assertRaises(focus.FocusError):
            focus.SessionFactory(tmp / "missing.json")

        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        factory = focus.SessionFactory(auth)
        session = factory.get()
        self.assertIs(session, factory.get())
        self.assertIn("User-Agent", session.headers)


class RequestGateTests(unittest.TestCase):
    def test_gate_spaces_acquires(self) -> None:
        gate = focus.RequestGate(0.05)
        start = time.monotonic()
        self.assertTrue(gate.acquire())
        self.assertTrue(gate.acquire())
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.035)

    def test_gate_zero_interval_does_not_wait(self) -> None:
        gate = focus.RequestGate(0)
        start = time.monotonic()
        for _ in range(5):
            self.assertTrue(gate.acquire())
        self.assertLess(time.monotonic() - start, 0.05)

    def test_gate_cancellation(self) -> None:
        gate = focus.RequestGate(10)
        event = threading.Event()
        event.set()
        self.assertFalse(gate.acquire(event))

    def test_block_pauses_acquires(self) -> None:
        gate = focus.RequestGate(0)
        gate.block(0.05)
        start = time.monotonic()
        self.assertTrue(gate.acquire())
        self.assertGreaterEqual(time.monotonic() - start, 0.035)


if __name__ == "__main__":
    unittest.main()
