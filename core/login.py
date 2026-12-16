"""
Browserless Productsup (Keycloak) login flow.

Drives the Keycloak login forms with plain HTTP requests and writes the
resulting cookies to a Playwright-compatible storage_state JSON file.

The flow is a small state machine so that both the CLI (`login_demo.py`)
and the GUI (`ui/gui.py`) can drive it without launching a browser:

    flow = LoginFlow(out=Path("pu_auth.json"), email="me@example.com")
    step = flow.start()
    while step.kind not in ("done", "error"):
        # step.kind: "username" | "password" | "otp" | "select"
        step = flow.submit(answer)

`LoginStep.error` is non-empty when a submission was rejected and the
same field should be entered again.
"""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from .http_retry import DEFAULT_BACKOFF, DEFAULT_RETRIES, request_with_retry
from .settings import resolve_path, section

_hosts = section("hosts")
_endpoints = section("endpoints")
_http = section("http")
_paths = section("paths")
_validation = section("validation")

AUTH_HOST = str(_hosts["auth_host"])
COOKIE_DOMAIN_SUFFIX = str(_hosts["cookie_domain_suffix"])
DEFAULT_URL = str(_endpoints["login_default_url"])
MARKERS = tuple(_validation["page_markers"])
AUTH_FILE = resolve_path(_paths["auth_file"])
DEBUG_FILE = resolve_path(_paths["login_debug_file"])
UA = str(_http["user_agent"])
REQUEST_TIMEOUT = float(_http["request_timeout"])
MAX_STEPS = int(section("login")["max_steps"])


@dataclass(frozen=True)
class LoginStep:
    """What the caller has to do next."""

    kind: str  # username | password | otp | select | done | error
    prompt: str = ""
    options: tuple[str, ...] = ()
    error: str = ""
    message: str = ""
    title: str = ""
    url: str = ""
    needs_email: bool = False
    cookies: tuple[dict[str, Any], ...] = ()


# ---------------------------------------------------------------------------
# HTML form parsing
# ---------------------------------------------------------------------------


class FormParser(HTMLParser):
    """Collect <form> elements with their inputs / buttons / links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, Any]] = []
        self.links: list[dict[str, str]] = []
        self._cur: dict[str, Any] | None = None
        self._in_title = False
        self._title_parts: list[str] = []
        self._link: dict[str, str] | None = None

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._title_parts)).strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a: dict[str, str] = {}
        for k, v in attrs:
            a[k.lower()] = v if v is not None else ""

        if tag == "form":
            self._cur = {
                "id": a.get("id", ""),
                "action": html.unescape(a.get("action", "")),
                "method": (a.get("method") or "post").lower(),
                "inputs": [],
                "buttons": [],
            }
            self.forms.append(self._cur)
            return

        if tag == "title":
            self._in_title = True
            return

        if tag == "a":
            href = html.unescape(a.get("href", ""))
            self._link = {"href": href, "text": ""}
            self.links.append(self._link)
            return

        if self._cur is None:
            return

        if tag == "input":
            itype = (a.get("type") or "text").lower()
            if itype in ("image", "reset"):
                return
            self._cur["inputs"].append(
                {
                    "tag": "input",
                    "type": itype,
                    "name": a.get("name", ""),
                    "value": html.unescape(a.get("value", "")),
                    "checked": "checked" in a,
                    "disabled": "disabled" in a,
                    "text": "",
                }
            )
        elif tag == "button":
            btype = (a.get("type") or "submit").lower()
            self._cur["buttons"].append(
                {
                    "tag": "button",
                    "type": btype,
                    "name": a.get("name", ""),
                    "value": html.unescape(a.get("value", "")),
                    "checked": False,
                    "disabled": "disabled" in a,
                    "text": "",
                }
            )

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._link is not None:
            self._link["text"] += data
        if self._cur is not None and self._cur["buttons"]:
            self._cur["buttons"][-1]["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._cur = None
        elif tag == "title":
            self._in_title = False
        elif tag == "a":
            if self._link is not None:
                self._link["text"] = re.sub(r"\s+", " ", self._link["text"]).strip()
            self._link = None


def parse_page(html_text: str) -> FormParser:
    p = FormParser()
    try:
        p.feed(html_text)
        p.close()
    except Exception:  # noqa: BLE001
        pass
    return p


# ---------------------------------------------------------------------------
# Page classification helpers
# ---------------------------------------------------------------------------


def _input_names(form: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for inp in form.get("inputs", []):
        name = inp.get("name")
        if name and name not in out:
            out[name] = inp
    return out


def _visible_input(form: dict[str, Any], name: str) -> dict[str, Any] | None:
    for inp in form.get("inputs", []):
        if inp.get("name") == name and inp.get("type") not in ("hidden", "submit", "button"):
            return inp
    return None


def classify_page(parsed: FormParser) -> tuple[str, dict[str, Any] | None]:
    """
    Return (kind, form):
        kind = "authed" | "password" | "otp" | "username" | "select" | "unknown"
    """
    candidates: list[tuple[int, dict[str, Any]]] = []
    for form in parsed.forms:
        score = 0
        if _visible_input(form, "password"):
            score = 100
        elif any(_visible_input(form, n) for n in ("otp", "totp", "code", "pin")):
            score = 90
        elif _visible_input(form, "username"):
            score = 80
        if score:
            candidates.append((score, form))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        form = candidates[0][1]
        if _visible_input(form, "password"):
            return "password", form
        if any(_visible_input(form, n) for n in ("otp", "totp", "code", "pin")):
            return "otp", form
        return "username", form

    # No text-input login form: maybe an authenticator / method selection page.
    for form in parsed.forms:
        has_choice = any(
            b.get("name") and b.get("type") in ("submit", "button")
            for b in form["inputs"] + form["buttons"]
        )
        if has_choice:
            return "select", form
    return "unknown", None


def extract_error(html_text: str) -> str:
    """Best-effort extraction of a Keycloak error / feedback message."""
    chunks: list[str] = []
    patterns = (
        r'<(div|span|p|li)[^>]*(?:id|class)="[^"]*(?:error|alert|feedback)[^"]*"[^>]*>(.*?)</\1>',
    )
    for pat in patterns:
        for m in re.finditer(pat, html_text, re.S | re.I):
            text = re.sub(r"<[^>]+>", " ", m.group(2))
            text = re.sub(r"\s+", " ", html.unescape(text)).strip()
            if text and text not in chunks and len(text) < 400:
                chunks.append(text)
    return " | ".join(chunks[:4])


def build_form_data(
    form: dict[str, Any],
    overrides: dict[str, str],
    remember: bool,
    include_submit: bool = True,
) -> dict[str, str]:
    data: dict[str, str] = {}
    for inp in form.get("inputs", []):
        if inp.get("disabled"):
            continue
        name = inp.get("name")
        if not name:
            continue
        itype = inp.get("type", "text")

        if itype in ("submit", "button", "image", "reset"):
            continue
        if itype == "checkbox":
            if name == "rememberMe":
                if remember:
                    data[name] = "on"
            elif inp.get("checked"):
                data[name] = inp.get("value") or "on"
            continue
        if itype == "radio":
            if inp.get("checked"):
                data[name] = inp.get("value", "")
            continue
        if itype == "hidden":
            data[name] = inp.get("value", "")
            continue

        if name in overrides:
            data[name] = overrides[name]
        elif inp.get("value"):
            data[name] = inp["value"]

    if not include_submit:
        return data

    # Include a named submit control (Keycloak login form uses name="login").
    for inp in form.get("inputs", []):
        if inp.get("type") == "submit" and inp.get("name"):
            data[inp["name"]] = inp.get("value", "")
            break
    else:
        for btn in form.get("buttons", []):
            if btn.get("type") == "submit" and btn.get("name"):
                data[btn["name"]] = btn.get("value", "")
                break

    return data


def _is_authed_response(resp: requests.Response) -> bool:
    host = (urlparse(resp.url).hostname or "").lower()
    if AUTH_HOST in host or resp.status_code != 200:
        return False
    if "kc-form-login" in resp.text:
        return False
    return host.endswith(COOKIE_DOMAIN_SUFFIX)


def _choice_options(parsed: FormParser) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    options: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for form in parsed.forms:
        for item in form["inputs"] + form["buttons"]:
            if item.get("type") in ("submit", "button") and item.get("name"):
                label = (
                    item.get("text")
                    or item.get("value")
                    or item.get("name")
                    or "?"
                )
                options.append((label, form, item))
    return options


def _preferred_option(
    options: list[tuple[str, dict[str, Any], dict[str, Any]]],
) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    for option in options:
        if re.search(r"authenticator|otp|totp|one[- ]time|code|验证", option[0], re.I):
            return option
    return None


# ---------------------------------------------------------------------------
# Login state machine
# ---------------------------------------------------------------------------


class LoginFlow:
    """Drive a Keycloak login over plain requests, one step at a time."""

    def __init__(
        self,
        url: str = DEFAULT_URL,
        out: Path | str = AUTH_FILE,
        *,
        remember: bool = True,
        email: str | None = None,
        debug_file: Path | str = DEBUG_FILE,
        timeout: float = REQUEST_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        backoff: float = DEFAULT_BACKOFF,
    ) -> None:
        self.url = url
        self.out = Path(out)
        self.remember = remember
        self.email = email or ""
        self.debug_file = Path(debug_file)
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff

        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        self._pending: dict[str, Any] | None = None
        self._started = False
        self._steps = 0

    # -- public API --------------------------------------------------------

    def set_email(self, email: str) -> None:
        self.email = (email or "").strip()

    def start(self) -> LoginStep:
        if self._started:
            return self._fail("登录流程已启动。")
        self._started = True
        try:
            resp = request_with_retry(
                self._session,
                "GET",
                self.url,
                retries=self.retries,
                backoff=self.backoff,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            return self._fail(f"网络请求失败: {type(exc).__name__}: {exc}")
        return self._advance(resp)

    def submit(self, value: str) -> LoginStep:
        if self._pending is None:
            return self._fail("当前没有等待提交的登录步骤。")
        kind = self._pending["kind"]
        form = self._pending["form"]
        where = self._pending["where"]
        value = (value or "").strip()

        if kind == "select":
            return self._submit_select(value)
        if not value:
            return LoginStep(
                kind=kind,
                prompt=self._prompt_for(kind),
                error="请输入内容。",
                title=self._pending.get("title", ""),
                url=where,
                needs_email=bool(self._pending.get("needs_email")),
            )

        if kind == "username":
            overrides = {"username": value}
            self.email = value
        elif kind == "password":
            overrides = {"password": value}
            if form and _visible_input(form, "username") and self.email:
                overrides["username"] = self.email
        else:  # otp
            otp_name = next(
                (
                    n
                    for n in ("otp", "totp", "code", "pin")
                    if form and _visible_input(form, n)
                ),
                None,
            )
            if otp_name is None:
                return self._fail("未找到验证码输入框。")
            overrides = {otp_name: value}

        data = build_form_data(form, overrides, self.remember)
        resp = self._post_form(form, data, where, self._pending.get("page_url"))
        if isinstance(resp, LoginStep):
            return resp
        return self._advance(resp, submitted_kind=kind)

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _prompt_for(kind: str) -> str:
        return {
            "username": "Email",
            "password": "密码",
            "otp": "Authenticator 验证码",
            "select": "选择验证方式",
        }.get(kind, "")

    def _fail(self, message: str) -> LoginStep:
        self._pending = None
        return LoginStep(kind="error", error=message, message=message)

    def _dump_debug(self, html_text: str) -> None:
        try:
            self.debug_file.parent.mkdir(parents=True, exist_ok=True)
            self.debug_file.write_text(html_text, encoding="utf-8")
        except OSError:
            pass

    def _post_form(
        self,
        form: dict[str, Any],
        data: dict[str, str],
        where: str,
        page_url: str | None = None,
        *,
        allow_redirects: bool = True,
    ) -> requests.Response | LoginStep:
        if form is None or not form.get("action"):
            if self._pending and self._pending.get("raw_html"):
                self._dump_debug(self._pending["raw_html"])
            return self._fail("登录表单缺少 action。")
        action = urljoin(page_url or where or self.url, html.unescape(form["action"]))
        try:
            return request_with_retry(
                self._session,
                "POST",
                action,
                retries=self.retries,
                backoff=self.backoff,
                data=data,
                headers={"Referer": where},
                timeout=self.timeout,
                allow_redirects=allow_redirects,
            )
        except requests.RequestException as exc:
            return self._fail(f"提交失败: {type(exc).__name__}: {exc}")

    def _advance(self, resp: requests.Response, submitted_kind: str | None = None) -> LoginStep:
        self._steps += 1
        if self._steps > MAX_STEPS:
            return self._fail("登录步骤过多，已中止。")

        if _is_authed_response(resp):
            return self._finish()

        parsed = parse_page(resp.text)
        kind, form = classify_page(parsed)
        where = resp.url.split("?")[0]
        err = extract_error(resp.text) if submitted_kind else ""
        message = err
        if submitted_kind and kind == submitted_kind and kind != "select" and not message:
            message = f"仍停留在 {kind} 步骤，请重试。"

        if kind == "unknown":
            self._dump_debug(resp.text)
            detail = f"未识别的登录页面: {where}"
            if parsed.title:
                detail += f"，标题: {parsed.title}"
            if err:
                detail += f"，提示: {err}"
            return self._fail(detail)

        if kind == "select":
            options = _choice_options(parsed)
            if not options:
                self._dump_debug(resp.text)
                return self._fail("未识别的登录步骤：没有可用的选择项。")
            preferred = _preferred_option(options)
            if preferred is not None:
                resp2 = self._submit_choice(preferred, resp.url, where)
                if isinstance(resp2, LoginStep):
                    return resp2
                return self._advance(resp2, submitted_kind="select")
            self._pending = {
                "kind": "select",
                "form": form,
                "where": where,
                "url": where,
                "page_url": resp.url,
                "title": parsed.title,
                "options": options,
                "raw_html": resp.text,
            }
            return LoginStep(
                kind="select",
                prompt=self._prompt_for("select"),
                options=tuple(o[0] for o in options),
                error=message,
                title=parsed.title,
                url=where,
            )

        needs_email = (
            kind == "password"
            and form is not None
            and _visible_input(form, "username") is not None
            and not self.email
        )
        self._pending = {
            "kind": kind,
            "form": form,
            "where": where,
            "url": where,
            "page_url": resp.url,
            "title": parsed.title,
            "needs_email": needs_email,
            "raw_html": resp.text,
        }
        return LoginStep(
            kind=kind,
            prompt=self._prompt_for(kind),
            error=message,
            title=parsed.title,
            url=where,
            needs_email=needs_email,
        )

    def _submit_select(self, value: str) -> LoginStep:
        pending = self._pending or {}
        options: list[tuple[str, dict[str, Any], dict[str, Any]]] = pending.get(
            "options", []
        )
        chosen = None
        if value.isdigit():
            idx = int(value) - 1
            if 0 <= idx < len(options):
                chosen = options[idx]
        if chosen is None:
            for option in options:
                if option[0].strip() == value:
                    chosen = option
                    break
        if chosen is None:
            return LoginStep(
                kind="select",
                prompt=self._prompt_for("select"),
                options=tuple(o[0] for o in options),
                error="无效选择，请输入序号。",
                title=pending.get("title", ""),
                url=pending.get("url", ""),
            )
        where = pending.get("where", "")
        resp = self._submit_choice(chosen, self._current_url(), where)
        if isinstance(resp, LoginStep):
            return resp
        return self._advance(resp, submitted_kind="select")

    def _current_url(self) -> str:
        pending = self._pending or {}
        return pending.get("page_url") or pending.get("url") or self.url

    def _submit_choice(
        self,
        chosen: tuple[str, dict[str, Any], dict[str, Any]],
        current_url: str,
        where: str,
    ) -> requests.Response | LoginStep:
        _label, form, item = chosen
        data = build_form_data(form, {}, self.remember, include_submit=False)
        if item.get("name"):
            data[item["name"]] = item.get("value", "") or "on"
        raw_action = html.unescape(form["action"])
        action = urljoin(current_url or where or self.url, raw_action) if raw_action else current_url
        try:
            if form.get("method") == "get":
                return request_with_retry(
                    self._session,
                    "GET",
                    action,
                    retries=self.retries,
                    backoff=self.backoff,
                    params=data,
                    headers={"Referer": where},
                    timeout=self.timeout,
                )
            return request_with_retry(
                self._session,
                "POST",
                action,
                retries=self.retries,
                backoff=self.backoff,
                data=data,
                headers={"Referer": where},
                timeout=self.timeout,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            return self._fail(f"提交选择失败: {type(exc).__name__}: {exc}")

    def _finish(self) -> LoginStep:
        try:
            verify = request_with_retry(
                self._session,
                "GET",
                self.url,
                retries=self.retries,
                backoff=self.backoff,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            return self._fail(f"验证请求失败: {type(exc).__name__}: {exc}")

        if not _is_authed_response(verify):
            self._dump_debug(verify.text)
            return self._fail(
                f"仍未通过认证: {verify.status_code} {verify.url.split('?')[0]}"
            )

        missing = [m for m in MARKERS if m not in verify.text]
        if missing:
            self._dump_debug(verify.text)
            return self._fail(
                f"页面已打开但缺少登录后内容标记: {', '.join(missing)}"
            )

        state = build_storage_state(self._session)
        try:
            _atomic_write_json(self.out, state)
        except OSError as exc:
            return self._fail(f"写入 {self.out} 失败: {exc}")

        cookies = tuple(state["cookies"])
        message = (
            f"验证成功（{verify.status_code}，"
            f"{len(verify.content) / 1024:.0f} KB），已写入 {self.out}"
            f"（{len(cookies)} 个 cookie）"
        )
        self._pending = None
        return LoginStep(kind="done", message=message, cookies=cookies)


# ---------------------------------------------------------------------------
# storage_state output
# ---------------------------------------------------------------------------


def _norm_samesite(value: str | None) -> str:
    if not value:
        return "Lax"
    v = value.strip().lower()
    return {"none": "None", "lax": "Lax", "strict": "Strict"}.get(v, "Lax")


def build_storage_state(session: requests.Session) -> dict[str, Any]:
    cookies: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for c in session.cookies:
        key = (c.name, c.domain or "", c.path or "/")
        if key in seen or not c.name:
            continue
        seen.add(key)
        rest = {
            str(k).lower(): v
            for k, v in (getattr(c, "_rest", None) or {}).items()
        }
        expires = c.expires if c.expires else -1
        cookies.append(
            {
                "name": c.name,
                "value": c.value or "",
                "domain": c.domain or "",
                "path": c.path or "/",
                "expires": expires,
                "httpOnly": "httponly" in rest,
                "secure": bool(c.secure),
                "sameSite": _norm_samesite(
                    rest.get("samesite") if isinstance(rest.get("samesite"), str) else None
                ),
            }
        )
    return {"cookies": cookies, "origins": []}


def cookie_expiry_text(cookie: dict[str, Any]) -> str:
    exp = cookie.get("expires", -1)
    if isinstance(exp, (int, float)) and exp > 0:
        left = max(0, int((exp - time.time()) / 60))
        return f"{left} 分钟后过期"
    return "会话 cookie"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
