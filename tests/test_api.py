from __future__ import annotations

import unittest
from unittest import mock

from core import api


class _FakeResponse:
    def __init__(self, status_code=200, *, json_data=None, text="", content_type="application/json"):
        self.status_code = status_code
        self._json_data = json_data
        self._json_error = json_data is None
        self.text = text
        self.headers = {"Content-Type": content_type}

    def json(self):
        if self._json_error:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._json_data


class PuApiClientTests(unittest.TestCase):
    def _client(self) -> api.PuApiClient:
        return api.PuApiClient("clientid:secretvalue", "https://api.example.test")

    def test_non_json_html_response_reports_content_type_and_host_hint(self) -> None:
        response = _FakeResponse(
            text="<!DOCTYPE html><html></html>",
            content_type="text/html; charset=utf-8",
        )
        client = self._client()
        with mock.patch.object(api, "request_with_retry", return_value=response):
            with self.assertRaises(api.PuHttpError) as ctx:
                client.list_projects()
        message = str(ctx.exception)
        self.assertIn(
            "Non-JSON response from https://api.example.test/platform/v2/projects",
            message,
        )
        self.assertIn("content-type: text/html", message)
        self.assertIn("hosts.api_base_url", message)
        self.assertIn("platform-api.productsup.io", message)

    def test_non_json_non_html_response_has_no_html_hint(self) -> None:
        response = _FakeResponse(text="not json", content_type="text/plain")
        client = self._client()
        with mock.patch.object(api, "request_with_retry", return_value=response):
            with self.assertRaises(api.PuHttpError) as ctx:
                client.list_projects()
        message = str(ctx.exception)
        self.assertIn("content-type: text/plain", message)
        self.assertNotIn("hosts.api_base_url", message)

    def test_json_projects_are_parsed(self) -> None:
        response = _FakeResponse(
            json_data={"success": True, "Projects": [{"id": 1, "name": "Demo"}]}
        )
        client = self._client()
        with mock.patch.object(api, "request_with_retry", return_value=response):
            projects = client.list_projects()
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0].id, "1")
        self.assertEqual(projects[0].name, "Demo")


if __name__ == "__main__":
    unittest.main()
