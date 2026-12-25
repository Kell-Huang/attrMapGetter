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


class DefaultUrlTests(unittest.TestCase):
    def test_default_login_url_is_channel_free(self) -> None:
        from urllib.parse import urlparse

        parsed = urlparse(login.DEFAULT_URL)
        self.assertEqual(parsed.scheme, "https")
        self.assertTrue(parsed.hostname)
        self.assertNotIn("/channel/", parsed.path)
        self.assertIn(parsed.path, ("", "/"))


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

        def fake_request(session, method, url, **kwargs):
            nonlocal get_count
            calls.append((method, url, kwargs))
            if method == "GET":
                get_count += 1
                return _Resp(url, LOGIN_HTML)
            if kwargs.get("data", {}).get("password") == "old-password":
                return _Resp(
                    "https://auth.productsup.com/realms/productsup/login-actions/required-action",
                    RESET_HTML,
                )
            session.cookies.set(
                "PHPSESSID", "sess-123", domain=".productsup.com", path="/"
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
            names = {cookie["name"] for cookie in step.cookies}
            self.assertIn("PHPSESSID", names)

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


FORBIDDEN_HTML = """<!DOCTYPE html>
<html><head><title>ProductsUp Dataflow</title></head><body>
<h1>403 Forbidden</h1>
<p>You do not have sufficient permissions to access this page.</p>
</body></html>"""

OTP_HTML = """<!DOCTYPE html>
<html><head><title>Sign in to Productsup</title></head><body>
<form id="kc-otp-login-form" action="https://auth.productsup.com/realms/productsup/login-actions/authenticate" method="post">
  <input id="otp" name="otp" type="text">
  <input name="login" type="submit" value="Submit">
</form>
</body></html>"""

LOGIN_ERROR_HTML = LOGIN_HTML.replace(
    "</form>",
    '<div id="input-error" class="alert alert-error">'
    "Invalid username or password.</div></form>",
)

LOGIN_ROOT = "https://dataflow.productsup.com/"
AUTH_LOGIN_URL = (
    "https://auth.productsup.com/realms/productsup/protocol/openid-connect/auth?x=1"
)


class LoginLandingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="amg_login_landing_"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )
        self.out = self.tmp / "pu_auth.json"
        self.debug = self.tmp / "_login_debug.html"

    def _flow(self) -> login.LoginFlow:
        return login.LoginFlow(
            url=LOGIN_ROOT,
            out=self.out,
            email="me@example.com",
            debug_file=self.debug,
        )

    def _set_phpsessid(self, session) -> None:
        session.cookies.set(
            "PHPSESSID", "sess-123", domain=".productsup.com", path="/"
        )

    def test_root_landing_after_login_saves_session(self) -> None:
        gets = 0

        def fake_request(session, method, url, **_kwargs):
            nonlocal gets
            if method == "GET":
                gets += 1
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            self._set_phpsessid(session)
            return _Resp(
                LOGIN_ROOT, "<!DOCTYPE html><html><body>Home</body></html>"
            )

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            step = flow.start()
            self.assertEqual(step.kind, "password")
            step = flow.submit("secret")
        self.assertEqual(gets, 1)
        self.assertEqual(step.kind, "done")
        self.assertIn("Authenticated successfully", step.message)
        self.assertNotIn("markers", step.message)
        self.assertTrue(self.out.exists())
        names = {cookie["name"] for cookie in step.cookies}
        self.assertIn("PHPSESSID", names)

    def test_root_landing_without_session_cookie_fails(self) -> None:
        def fake_request(_session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            return _Resp(
                LOGIN_ROOT, "<!DOCTYPE html><html><body>Home</body></html>"
            )

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            flow.start()
            step = flow.submit("secret")
        self.assertEqual(step.kind, "error")
        self.assertIn("no session cookie", step.error)
        self.assertFalse(self.out.exists())

    def test_403_landing_after_login_with_cookie_saves_session(self) -> None:
        def fake_request(session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            self._set_phpsessid(session)
            session.cookies.set(
                "KEYCLOAK_SESSION",
                "kc-session",
                domain="auth.productsup.com",
                path="/realms/productsup/",
            )
            return _Resp(LOGIN_ROOT, FORBIDDEN_HTML, status_code=403)

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            step = flow.start()
            self.assertEqual(step.kind, "password")
            step = flow.submit("secret")
        self.assertEqual(step.kind, "done")
        self.assertIn("Authenticated successfully", step.message)
        self.assertIn("HTTP 403", step.message)
        self.assertIn("no access", step.message)
        self.assertTrue(self.out.exists())
        names = {cookie["name"] for cookie in step.cookies}
        self.assertIn("PHPSESSID", names)
        self.assertIn("KEYCLOAK_SESSION", names)
        self.assertIsNone(flow._pending)

    def test_403_landing_without_session_cookie_reports_no_access(self) -> None:
        def fake_request(_session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            return _Resp(LOGIN_ROOT, FORBIDDEN_HTML, status_code=403)

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            step = flow.start()
            step = flow.submit("secret")
        self.assertEqual(step.kind, "error")
        self.assertEqual(
            step.error,
            f"Signed in, but no access to {LOGIN_ROOT} (HTTP 403)",
        )
        self.assertNotIn("Unrecognized login page", step.error)
        self.assertFalse(self.out.exists())

    def test_landing_with_only_keycloak_cookie_fails(self) -> None:
        def fake_request(session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            session.cookies.set(
                "KEYCLOAK_SESSION",
                "kc-session",
                domain="auth.productsup.com",
                path="/realms/productsup/",
            )
            return _Resp(LOGIN_ROOT, FORBIDDEN_HTML, status_code=403)

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            flow.start()
            step = flow.submit("secret")
        self.assertEqual(step.kind, "error")
        self.assertIn("no dataflow session cookie", step.error)
        self.assertIn("HTTP 403", step.error)
        self.assertFalse(self.out.exists())

    def test_wrong_password_stays_on_auth_login_page(self) -> None:
        post_url = (
            "https://auth.productsup.com/realms/productsup/login-actions/authenticate"
        )

        def fake_request(_session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            return _Resp(post_url, LOGIN_ERROR_HTML)

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            flow.start()
            step = flow.submit("wrong-password")
        self.assertEqual(step.kind, "password")
        self.assertIn("Invalid username or password", step.error)
        self.assertEqual(flow._pending["kind"], "password")
        self.assertFalse(self.out.exists())

    def test_otp_step_stays_on_auth_page(self) -> None:
        post_url = (
            "https://auth.productsup.com/realms/productsup/login-actions/authenticate"
        )

        def fake_request(_session, method, _url, **_kwargs):
            if method == "GET":
                return _Resp(AUTH_LOGIN_URL, LOGIN_HTML)
            return _Resp(post_url, OTP_HTML)

        with mock.patch.object(login, "request_with_retry", side_effect=fake_request):
            flow = self._flow()
            flow.start()
            step = flow.submit("secret")
        self.assertEqual(step.kind, "otp")
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
