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


class _FakeRng:
    def __init__(self, value: float) -> None:
        self.value = value
        self.calls: list[tuple[float, float]] = []

    def uniform(self, a: float, b: float) -> float:
        self.calls.append((a, b))
        return self.value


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

    def test_gate_samples_interval_from_range(self) -> None:
        rng = _FakeRng(0.3)
        gate = focus.RequestGate(0.1, 0.4, rng=rng)
        self.assertEqual(gate._sample_interval(), 0.3)
        self.assertEqual(rng.calls, [(0.1, 0.4)])
        fixed = focus.RequestGate(0.5)
        self.assertEqual(fixed._sample_interval(), 0.5)

    def test_gate_interval_is_randomized_and_bounded(self) -> None:
        gate = focus.RequestGate(0.01, 0.03)
        for _ in range(10):
            value = gate._sample_interval()
            self.assertGreaterEqual(value, 0.01)
            self.assertLessEqual(value, 0.03)

    def test_gate_batch_pause_delays_next_acquire(self) -> None:
        gate = focus.RequestGate(
            0, batch_every=2, batch_pause_min=0.05, batch_pause_max=0.05
        )
        self.assertTrue(gate.acquire())
        self.assertTrue(gate.acquire())
        start = time.monotonic()
        self.assertTrue(gate.acquire())
        self.assertGreaterEqual(time.monotonic() - start, 0.035)

    def test_gate_batch_pause_samples_range(self) -> None:
        rng = _FakeRng(7.5)
        gate = focus.RequestGate(
            0,
            batch_every=1,
            batch_pause_min=5.0,
            batch_pause_max=10.0,
            rng=rng,
        )
        self.assertTrue(gate.acquire())
        self.assertEqual(rng.calls, [(5.0, 10.0)])


if __name__ == "__main__":
    unittest.main()
