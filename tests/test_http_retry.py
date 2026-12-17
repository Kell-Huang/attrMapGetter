from __future__ import annotations

import threading
import unittest
from unittest import mock

import requests

from core import http_retry


class FakeResponse:
    def __init__(self, status: int, headers: dict | None = None) -> None:
        self.status_code = status
        self.headers = headers or {}
        self.closed = False

    def close(self) -> None:
        self.closed = True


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


class HttpRetryTests(unittest.TestCase):
    def test_success_returns_without_retry(self) -> None:
        session = FakeSession([FakeResponse(200)])
        resp = http_retry.request_with_retry(
            session, "get", "https://example.test/a", retries=2, backoff=0
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][0], "GET")

    def test_non_retryable_status_returns_immediately(self) -> None:
        session = FakeSession([FakeResponse(404)])
        resp = http_retry.request_with_retry(
            session, "GET", "https://example.test/a", retries=3, backoff=0
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(len(session.calls), 1)

    def test_retries_retryable_status_and_records_backoff(self) -> None:
        session = FakeSession(
            [FakeResponse(503), FakeResponse(503), FakeResponse(200)]
        )
        with mock.patch.object(http_retry, "RETRY_JITTER", 0.0), \
                mock.patch.object(http_retry, "_sleep_interruptibly") as sleep:
            resp = http_retry.request_with_retry(
                session, "GET", "https://example.test/a", retries=2, backoff=0.5
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(
            sleep.call_args_list, [mock.call(0.5, None), mock.call(1.0, None)]
        )

    def test_retry_after_header_is_honored_and_clamped(self) -> None:
        session = FakeSession(
            [FakeResponse(429, {"Retry-After": "10"}), FakeResponse(200)]
        )
        with mock.patch.object(http_retry, "RETRY_JITTER", 0.0), \
                mock.patch.object(http_retry, "_sleep_interruptibly") as sleep:
            http_retry.request_with_retry(
                session, "GET", "https://example.test/a", retries=1, backoff=0.5
            )
        self.assertEqual(sleep.call_args_list, [mock.call(10.0, None)])

    def test_jitter_seconds_scales_within_bounds(self) -> None:
        with mock.patch.object(http_retry.random, "uniform", return_value=1.2) as u:
            self.assertEqual(http_retry.jitter_seconds(10.0), 12.0)
        u.assert_called_once_with(0.8, 1.2)
        self.assertEqual(http_retry.jitter_seconds(0.0), 0.0)
        self.assertEqual(http_retry.jitter_seconds(5.0, jitter=0.0), 5.0)

    def test_retry_backoff_uses_jitter(self) -> None:
        session = FakeSession([FakeResponse(503), FakeResponse(200)])
        with mock.patch.object(http_retry, "RETRY_JITTER", 0.2), \
                mock.patch.object(http_retry.random, "uniform", return_value=1.2), \
                mock.patch.object(http_retry, "_sleep_interruptibly") as sleep:
            http_retry.request_with_retry(
                session, "GET", "https://example.test/a", retries=1, backoff=0.5
            )
        sleep.assert_called_once_with(0.6, None)

    def test_retry_after_parser(self) -> None:
        self.assertEqual(
            http_retry._retry_after_seconds(FakeResponse(429)), 0.0
        )
        self.assertEqual(
            http_retry._retry_after_seconds(
                FakeResponse(429, {"Retry-After": "not-a-number"})
            ),
            0.0,
        )
        self.assertEqual(
            http_retry._retry_after_seconds(
                FakeResponse(429, {"Retry-After": "999"})
            ),
            http_retry.MAX_RETRY_DELAY,
        )

    def test_exhausted_retryable_status_returns_last_response(self) -> None:
        session = FakeSession([FakeResponse(500), FakeResponse(502)])
        with mock.patch.object(http_retry, "_sleep_interruptibly"):
            resp = http_retry.request_with_retry(
                session, "GET", "https://example.test/a", retries=1, backoff=0
            )
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(len(session.calls), 2)

    def test_transport_error_is_retried_then_raises_last(self) -> None:
        first = requests.ConnectionError("first")
        second = requests.Timeout("second")
        session = FakeSession([first, second])
        with mock.patch.object(http_retry, "_sleep_interruptibly"):
            with self.assertRaises(requests.Timeout):
                http_retry.request_with_retry(
                    session, "GET", "https://example.test/a", retries=1, backoff=0
                )
        self.assertEqual(len(session.calls), 2)

    def test_transport_error_then_success(self) -> None:
        session = FakeSession([requests.ConnectionError("boom"), FakeResponse(200)])
        with mock.patch.object(http_retry, "_sleep_interruptibly"):
            resp = http_retry.request_with_retry(
                session, "GET", "https://example.test/a", retries=1, backoff=0
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(session.calls), 2)

    def test_cancellation_before_request(self) -> None:
        session = FakeSession([FakeResponse(200)])
        event = threading.Event()
        event.set()
        with self.assertRaises(http_retry.RequestCancelled):
            http_retry.request_with_retry(
                session, "GET", "https://example.test/a", cancel_event=event
            )
        self.assertEqual(session.calls, [])

    def test_cancellation_between_retries(self) -> None:
        event = threading.Event()

        class CancellingSession:
            def __init__(self) -> None:
                self.calls = 0

            def request(self, *args, **kwargs):
                self.calls += 1
                event.set()
                return FakeResponse(503)

        session = CancellingSession()
        with self.assertRaises(http_retry.RequestCancelled):
            http_retry.request_with_retry(
                session,
                "GET",
                "https://example.test/a",
                retries=3,
                backoff=0,
                cancel_event=event,
            )
        self.assertEqual(session.calls, 1)

    def test_negative_retries_treated_as_zero(self) -> None:
        session = FakeSession([FakeResponse(500)])
        resp = http_retry.request_with_retry(
            session, "GET", "https://example.test/a", retries=-5, backoff=0
        )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
