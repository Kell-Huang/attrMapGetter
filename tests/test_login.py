from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import login


LOGIN_HTML = """<!DOCTYPE html>
<html><head><title>Sign in to Productsup</title></head><body>
<form id="kc-form-login" action="https://auth.productsup.com/realms/productsup/login-actions/authenticate" method="post">
  <input type="hidden" name="execution" value="exec-login">
  <input id="username" name="username" type="text">
  <input id="password" name="password" type="password">
  <input name="login" type="submit" value="Sign In">
</form>
</body></html>"""

RESET_HTML = """<!DOCTYPE html>
<html><head><title>Update password</title></head><body>
<form id="kc-passwd-update-form" action="https://auth.productsup.com/realms/productsup/login-actions/required-action?execution=UPDATE_PASSWORD" method="post">
  <input type="hidden" name="execution" value="exec-reset">
  <input type="hidden" name="client_id" value="dataflow">
  <input id="password-new" name="password-new" type="password">
  <input id="password-confirm" name="password-confirm" type="password">
  <button name="submit" type="submit">Submit</button>
</form>
</body></html>"""

AUTHED_HTML = """<!DOCTYPE html>
<html><body>
<div class="source-columns">source</div>
<div class="intermediate-columns">intermediate</div>
</body></html>"""

SELECT_HTML = """<!DOCTYPE html>
<html><head><title>Sign in to Productsup</title></head><body>
<form id="kc-select-credential-form" action="https://auth.productsup.com/realms/productsup/login-actions/authenticate" method="post">
  <button name="authenticationExecution" type="submit" value="exec-otp">
    Authenticator application
  </button>
  <p>trailing text outside the button</p>
</form>
</body></html>"""


class _Resp:
    def __init__(self, url: str, text: str, status_code: int = 200) -> None:
        self.url = url
        self.text = text
        self.status_code = status_code
        self.content = text.encode("utf-8")


class ClassifyTests(unittest.TestCase):
    def test_login_form_is_password_not_reset(self) -> None:
        kind, _form = login.classify_page(login.parse_page(LOGIN_HTML))
        self.assertEqual(kind, "password")

    def test_update_password_form_is_recognized_as_password_reset(self) -> None:
        kind, form = login.classify_page(login.parse_page(RESET_HTML))
        self.assertEqual(kind, "password_reset")
        self.assertIsNotNone(form)
        self.assertEqual(
            login._password_reset_targets(form),
            ["password-new", "password-confirm"],
        )

    def test_two_password_inputs_with_legacy_names_is_reset(self) -> None:
        html = """<form action="/submit" method="post">
        <input name="password" type="password">
        <input name="password-confirm" type="password">
        <input name="login" type="submit" value="Save">
        </form>"""
        kind, form = login.classify_page(login.parse_page(html))
        self.assertEqual(kind, "password_reset")
        self.assertEqual(
            login._password_reset_targets(form),
            ["password", "password-confirm"],
        )

    def test_select_options_trim_button_text(self) -> None:
        parsed = login.parse_page(SELECT_HTML)
        options = login._choice_options(parsed)
        self.assertEqual([o[0] for o in options], ["Authenticator application"])
        preferred = login._preferred_option(options)
        self.assertIsNotNone(preferred)
        self.assertEqual(preferred[2]["value"], "exec-otp")


class LoginFlowResetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_login_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )

    def test_forced_password_reset_submits_new_password_and_confirmation(self) -> None:
        calls: list[tuple[str, str, dict]] = []
        get_count = 0

        def fake_request(_session, method, url, **kwargs):
            nonlocal get_count
            calls.append((method, url, kwargs))
            if method == "GET":
                get_count += 1
                if get_count == 1:
                    return _Resp(url, LOGIN_HTML)
                return _Resp(
                    "https://dataflow.productsup.com/index/overview/site/1/channel/2",
                    AUTHED_HTML,
                )
            if kwargs.get("data", {}).get("password") == "old-password":
                return _Resp(
                    "https://auth.productsup.com/realms/productsup/login-actions/required-action",
                    RESET_HTML,
                )
            return _Resp(
                "https://dataflow.productsup.com/index/overview/site/1/channel/2",
                AUTHED_HTML,
            )

        out = self.tmp / "pu_auth.json"
        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = login.LoginFlow(
                url="https://dataflow.productsup.com/index/overview/site/1/channel/2",
                out=out,
                email="me@example.com",
            )
            step = flow.start()
            self.assertEqual(step.kind, "password")

            step = flow.submit("old-password")
            self.assertEqual(step.kind, "password_reset")
            self.assertEqual(step.prompt, "New password")
            self.assertNotIn("specify password", step.error.lower())

            step = flow.submit("NewPass123!")
            self.assertEqual(step.kind, "done")
            self.assertTrue(out.exists())
            self.assertEqual(len(step.cookies), 0)

        reset_post = [
            kw["data"]
            for method, _url, kw in calls
            if method == "POST"
            and kw.get("data", {}).get("password-new") == "NewPass123!"
        ]
        self.assertEqual(len(reset_post), 1)
        data = reset_post[0]
        self.assertEqual(data["password-new"], "NewPass123!")
        self.assertEqual(data["password-confirm"], "NewPass123!")
        self.assertEqual(data["execution"], "exec-reset")
        self.assertEqual(data["client_id"], "dataflow")

    def test_rejected_new_password_stays_on_reset_step_with_keycloak_error(self) -> None:
        error_html = RESET_HTML.replace(
            "</form>",
            '<div id="input-error" class="alert alert-error">'
            "Password must be at least 12 characters.</div></form>",
        )

        def fake_request(_session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(
                    "https://dataflow.productsup.com/index/overview/site/1/channel/2",
                    LOGIN_HTML,
                )
            return _Resp(
                "https://auth.productsup.com/realms/productsup/login-actions/required-action",
                error_html,
            )

        out = self.tmp / "pu_auth.json"
        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = login.LoginFlow(
                url="https://dataflow.productsup.com/index/overview/site/1/channel/2",
                out=out,
                email="me@example.com",
            )
            flow.start()
            step = flow.submit("NewPass123!")
            self.assertEqual(step.kind, "password_reset")
            self.assertIn("at least 12 characters", step.error)
            self.assertIsNotNone(flow._pending)
            self.assertEqual(flow._pending["kind"], "password_reset")


if __name__ == "__main__":
    unittest.main()
