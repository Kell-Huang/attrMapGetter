from __future__ import annotations

import gc
import json
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest import mock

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

    def test_cookie_snapshot_is_stored_ignored_by_equality_and_repr(self) -> None:
        import requests

        session = requests.Session()
        session.cookies.set(
            "PHPSESSID", "abc", domain="dataflow.productsup.com", path="/"
        )
        snapshot = focus._cookie_snapshot(session)
        self.assertEqual(
            snapshot, (("PHPSESSID", "abc", "dataflow.productsup.com", "/"),)
        )
        target = focus.FocusTarget("export", "Attr", "c:1")
        plain = focus.FocusPage(target, html="<html></html>")
        with_cookies = focus.FocusPage(
            target, html="<html></html>", cookies=snapshot
        )
        self.assertEqual(plain, with_cookies)
        self.assertNotIn("abc", repr(with_cookies))
        self.assertEqual(with_cookies.cookies, snapshot)

    def test_focus_page_ok(self) -> None:
        target = focus.FocusTarget("export", "Attr", "c:1")
        self.assertTrue(focus.FocusPage(target, html="<html></html>").ok)
        self.assertFalse(focus.FocusPage(target, html="<html></html>", error="x").ok)
        self.assertFalse(focus.FocusPage(target).ok)

    def test_fetch_requests_passes_site_channel_and_reports_progress(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_req_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        requests = [
            focus.FocusRequest(
                focus.FocusTarget("export", "Exp", "c:1"), "100", "600"
            ),
            focus.FocusRequest(
                focus.FocusTarget("intermediate", "Inter", "Inter"),
                "200",
                "700",
            ),
        ]
        calls: list[tuple[str, str, str, str]] = []
        progress: list[tuple[int, int]] = []

        def fake_fetch_one(session, target, site_id, channel_id, **kwargs):
            calls.append((target.stage, target.attr, site_id, channel_id))
            return focus.FocusPage(target, html="<html></html>")

        with mock.patch.object(focus, "_fetch_one", side_effect=fake_fetch_one):
            pages = focus.fetch_requests(
                requests,
                auth,
                workers=1,
                gate=focus.RequestGate(0),
                on_progress=lambda done, total: progress.append((done, total)),
            )
        self.assertEqual(
            calls,
            [
                ("export", "Exp", "100", "600"),
                ("intermediate", "Inter", "200", "700"),
            ],
        )
        self.assertEqual([p.target.attr for p in pages], ["Exp", "Inter"])
        self.assertEqual(progress, [(1, 2), (2, 2)])

    def test_iter_requests_yields_completion_order_and_progress(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_iter_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        requests = [
            focus.FocusRequest(
                focus.FocusTarget("export", "Slow", "c:1"), "100", "600"
            ),
            focus.FocusRequest(
                focus.FocusTarget("export", "Fast", "c:2"), "100", "600"
            ),
        ]
        fast_done = threading.Event()

        def fake_fetch_one(session, target, site_id, channel_id, **kwargs):
            if target.attr == "Slow":
                fast_done.wait(timeout=2.0)
                # Let Fast return first so completion order is deterministic.
                time.sleep(0.05)
            else:
                fast_done.set()
            return focus.FocusPage(target, html="<html></html>")

        progress: list[tuple[int, int]] = []
        with mock.patch.object(focus, "_fetch_one", side_effect=fake_fetch_one):
            got = list(
                focus.iter_requests(
                    requests,
                    auth,
                    workers=2,
                    gate=focus.RequestGate(0),
                    on_progress=lambda done, total: progress.append(
                        (done, total)
                    ),
                )
            )
        self.assertEqual(
            [request.target.attr for _, request, _ in got], ["Fast", "Slow"]
        )
        self.assertEqual(progress, [(1, 2), (2, 2)])

    def test_iter_requests_honours_cancel_event(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_cancel_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        requests = [
            focus.FocusRequest(
                focus.FocusTarget("export", "A", "c:1"), "100", "600"
            ),
            focus.FocusRequest(
                focus.FocusTarget("export", "B", "c:2"), "100", "600"
            ),
        ]
        cancel = threading.Event()
        cancel.set()
        got = list(
            focus.iter_requests(
                requests,
                auth,
                workers=1,
                gate=focus.RequestGate(0),
                cancel_event=cancel,
            )
        )
        self.assertEqual([p.error for _, _, p in got], ["cancelled", "cancelled"])

    def test_iter_requests_cancels_queued_requests_when_closed_early(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_close_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        requests = [
            focus.FocusRequest(
                focus.FocusTarget("export", name, f"c:{i}"), "100", "600"
            )
            for i, name in enumerate("ABC", start=1)
        ]
        started: list[str] = []
        release = threading.Event()

        def fake_fetch_one(session, target, site_id, channel_id, **kwargs):
            started.append(target.attr)
            if target.attr == "B":
                release.wait(timeout=2.0)
            return focus.FocusPage(target, html="<html></html>")

        with mock.patch.object(focus, "_fetch_one", side_effect=fake_fetch_one):
            gen = focus.iter_requests(
                requests, auth, workers=1, gate=focus.RequestGate(0)
            )
            first = next(gen)
            self.assertEqual(first[1].target.attr, "A")
            gen.close()
            release.set()
            time.sleep(0.1)
        self.assertTrue(started)
        self.assertTrue(set(started) <= {"A", "B"})

    def test_iter_requests_releases_consumed_pages(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_gc_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        requests = [
            focus.FocusRequest(
                focus.FocusTarget("export", name, f"c:{i}"), "100", "600"
            )
            for i, name in enumerate("ABC", start=1)
        ]

        def fake_fetch_one(session, target, site_id, channel_id, **kwargs):
            return focus.FocusPage(target, html="<html>" + ("x" * 4096) + "</html>")

        with mock.patch.object(focus, "_fetch_one", side_effect=fake_fetch_one):
            gen = focus.iter_requests(
                requests, auth, workers=1, gate=focus.RequestGate(0)
            )
            first = next(gen)
            first_page_ref = weakref.ref(first[2])
            del first
            second = next(gen)
            gc.collect()
            self.assertIsNone(first_page_ref())
            self.assertIsNotNone(second[2])
            gen.close()

    def test_iter_requests_bounds_in_flight_requests(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_window_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        auth.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        requests = [
            focus.FocusRequest(
                focus.FocusTarget("export", name, f"c:{i}"), "100", "600"
            )
            for i, name in enumerate("ABCDE", start=1)
        ]
        started: list[str] = []

        def fake_fetch_one(session, target, site_id, channel_id, **kwargs):
            started.append(target.attr)
            return focus.FocusPage(target, html="<html></html>")

        with mock.patch.object(focus, "_fetch_one", side_effect=fake_fetch_one):
            gen = focus.iter_requests(
                requests, auth, workers=1, gate=focus.RequestGate(0)
            )
            first = next(gen)
            time.sleep(0.05)
            self.assertEqual(first[1].target.attr, "A")
            # workers=1 -> window of two outstanding futures plus the
            # yielded page; the rest of the batch must not be submitted yet.
            self.assertNotIn("D", started)
            self.assertNotIn("E", started)
            remaining = list(gen)
        self.assertEqual(len(remaining), 4)
        self.assertEqual(sorted(started), list("ABCDE"))

    def test_fetch_pages_delegates_to_fetch_requests(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="amg_focus_pages_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        auth = tmp / "auth.json"
        target = focus.FocusTarget("export", "Exp", "c:1")
        expected = [focus.FocusPage(target, html="<html></html>")]
        with mock.patch.object(
            focus, "fetch_requests", return_value=expected
        ) as fetch:
            pages = focus.fetch_pages([target], "100", "600", auth)
        self.assertEqual(pages, expected)
        requests = fetch.call_args.args[0]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].target, target)
        self.assertEqual(requests[0].site_id, "100")
        self.assertEqual(requests[0].channel_id, "600")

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

    def test_gate_rpm_cap_blocks_when_window_is_full(self) -> None:
        gate = focus.RequestGate(0, max_per_minute=2)
        self.assertTrue(gate.acquire())
        self.assertTrue(gate.acquire())
        now = focus.time.monotonic()
        self.assertGreater(gate._rpm_ready_at(now), now)

        cancel = threading.Event()
        result: list[bool] = []
        thread = threading.Thread(
            target=lambda: result.append(gate.acquire(cancel))
        )
        thread.start()
        time.sleep(0.05)
        self.assertTrue(thread.is_alive())
        cancel.set()
        thread.join(timeout=2.0)
        self.assertEqual(result, [False])

        # Entries that fell out of the 60s window are pruned.
        gate._recent[0] -= 61.0
        gate._recent[1] -= 61.0
        self.assertEqual(gate._rpm_ready_at(focus.time.monotonic()), 0.0)

    def test_global_gate_uses_configured_rpm_cap(self) -> None:
        self.assertEqual(
            focus.GATE._max_per_minute, focus.MAX_REQUESTS_PER_MINUTE
        )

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
