"""Single-account web login followed by OAuth on the same HTTP session.

The sequence follows toSub2's web-login-first approach. Password, email OTP,
TOTP, account selection and SMS still use this project's protocol owners.
HTTP access denials stop the flow; this module does not solve challenges or
change proxy routes. No login state is shared with other accounts.
"""

from __future__ import annotations

import logging
import uuid
from functools import partial
from urllib.parse import urlencode, urlparse

from . import oauth_helpers as helpers

_LOGGER = logging.getLogger(__name__)


def collect_web_login_tokens(
    data,
    *,
    proxy=None,
    timeout=180,
    phone_pool=None,
    phone_probe_only=False,
    email_otp_input=None,
    password_required=False,
):
    # Delayed import keeps oauth.py as the existing protocol/persistence facade.
    from . import oauth

    session = None
    try:
        did = str(uuid.uuid4())
        session = oauth._new_codex_session(proxy=proxy, device_id=did)
        flow = _WebLogin(
            session, data, did, proxy, timeout, email_otp_input, oauth, password_required=password_required
        )
        flow.login()
        flow.phase = "OAuth 授权"
        helpers._emit(_LOGGER, "[*] 网页登录已完成，使用同一会话继续 OAuth 授权")
        authorization = oauth._new_oauth_request()
        _, current_url = flow.follow(session, authorization["auth_url"])

        def finish_phone(session, authorization, did, current_url, proxy=None, phone_pool=None):
            flow.phase = "手机验证"
            return helpers.finish_phone_authorization_locked_impl(
                session,
                authorization,
                did,
                current_url,
                proxy,
                phone_pool,
                complete_phone_fn=oauth.complete_phone_verification,
                auto_phone_fn=oauth._auto_phone_verification,
                follow_redirects_fn=flow.follow,
                exchange_callback_fn=flow.exchange,
                select_workspace_if_needed_fn=flow.select_workspace,
                safe_url_fn=oauth._safe_url,
            )

        result = helpers.finish_authorization_impl(
            session,
            authorization,
            flow.did,
            current_url,
            proxy,
            phone_pool,
            phone_probe_only,
            exchange_callback_fn=flow.exchange,
            select_workspace_if_needed_fn=flow.select_workspace,
            finish_phone_locked_fn=finish_phone,
            safe_url_fn=oauth._safe_url,
        )
        if not result.get("ok"):
            phone_error = (result.get("phone_attempt") or {}).get("error")
            result.setdefault("error", phone_error or "web_login_oauth_not_completed")
        result.update(mode="codex_oauth_pkce", login_stage="web_login", login_method=flow.login_method)
        return result
    except Exception as exc:
        return {"ok": False, "mode": "codex_oauth_pkce", "login_stage": "web_login", "error": str(exc)}
    finally:
        if session is not None:
            session.close()


class _WebLogin:
    def __init__(self, session, data, did, proxy, timeout, email_input, protocol, *, password_required=False):
        self.session, self.data, self.did = session, data, did
        self.proxy, self.timeout, self.email_input = proxy, timeout, email_input
        self.protocol = protocol
        self.password_required = password_required
        self.phase = "网页登录"
        self.login_method = ""
        self.referer = helpers.endpoints.CHATGPT_BASE + "/"

    def request(self, session, method, url, **kwargs):
        allowed_statuses = kwargs.pop("allowed_statuses", ())
        parsed = urlparse(url)
        allowed = {urlparse(base).netloc for base in (helpers.AUTH_BASE, helpers.endpoints.CHATGPT_BASE)}
        if parsed.scheme != "https" or parsed.netloc not in allowed or parsed.username or parsed.password:
            raise RuntimeError("web_login_unexpected_redirect_origin")
        headers = helpers._oai_headers(
            self.did, {"Referer": self.referer, "Origin": f"{parsed.scheme}://{parsed.netloc}"}
        )
        headers.update({str(key).lower(): value for key, value in kwargs.pop("headers", {}).items()})
        kwargs.update(headers=headers, allow_redirects=False, attempts=1)
        kwargs.setdefault("timeout", 30)
        response = helpers.request_with_retry(session, method, url, **kwargs)
        if response.status_code >= 400 and response.status_code not in allowed_statuses:
            challenge = str(response.headers.get("cf-mitigated", "")).lower() == "challenge"
            helpers._emit(
                _LOGGER,
                f"[网页登录访问失败] {self.phase}返回 HTTP {response.status_code}，"
                f"CF 挑战响应头={'yes' if challenge else 'no'}；已停止当前流程。",
            )
            helpers.raise_if_session_circuit_open(session)
            raise RuntimeError(f"web_login_http_{response.status_code}")
        self.referer = url
        return response

    def navigate_request(self, session, method, url, **kwargs):
        return self.request(session, method, url, headers={"accept": "text/html,application/xhtml+xml"}, **kwargs)

    def follow(self, session, url, proxy=None, *, allowed_statuses=(), payload=None):
        from ..transport.http_utils import (
            json_or_raw,
            _select_callback_account,
            _select_callback_workspace,
            _is_workspace_interstitial_path,
        )

        def remember_step(response):
            nonlocal payload
            # This data belongs only to the immediately following auth step.
            # In particular, account selection can return workspaces that the
            # subsequent consent HTML and cookies do not repeat.
            payload = json_or_raw(response)

        visited = set()
        navigation = partial(self.navigate_request, allowed_statuses=allowed_statuses)
        for _ in range(8):
            if not url:
                raise RuntimeError("web_login_missing_continue_url")
            if self.is_oauth_callback(url):
                return None, url
            response, current = helpers.follow_redirects_impl(
                session, url, 18, request_fn=navigation, callback_predicate=self.is_oauth_callback
            )
            if self.is_oauth_callback(current):
                url = current
                continue
            parsed = urlparse(current)
            path = parsed.path.rstrip("/") or "/"
            if parsed.netloc != urlparse(helpers.AUTH_BASE).netloc:
                return response, current
            if path != "/choose-an-account" and not _is_workspace_interstitial_path(path):
                return response, current
            if current in visited:
                raise RuntimeError("web_login_repeated_account_selection")
            visited.add(current)
            is_account = path == "/choose-an-account"
            selector = _select_callback_account if is_account else _select_callback_workspace
            self.phase = "账号选择" if is_account else "工作区选择"
            options = {} if is_account else {"payload": payload}
            url = selector(
                session,
                helpers.AUTH_BASE,
                current,
                response.text,
                helpers._oai_headers(self.did),
                on_response=remember_step,
                **options,
            )
            helpers.raise_if_session_circuit_open(session)
            if not url:
                helpers._emit(_LOGGER, f"[网页登录] {self.phase}未完成，当前授权流程已停止")
                step = "account" if is_account else "workspace"
                raise RuntimeError(f"web_login_{step}_selection_required")
            self.referer = current
        raise RuntimeError("web_login_redirect_limit")

    @staticmethod
    def is_oauth_callback(url):
        expected, actual = urlparse(helpers.REDIRECT_URI), urlparse(url)
        return (actual.scheme, actual.netloc, actual.path) == (
            expected.scheme,
            expected.netloc,
            expected.path,
        ) and helpers._has_callback_code(url)

    @staticmethod
    def json(response):
        try:
            body = response.json()
        except (ValueError, TypeError):
            raise RuntimeError("web_login_expected_json") from None
        if not isinstance(body, dict):
            raise RuntimeError("web_login_expected_json_object")
        return body

    def login(self):
        chat = helpers.endpoints.CHATGPT_BASE
        helpers._emit(_LOGGER, "[*] 单次接码方式：网页登录后授权；正在建立网页登录会话")
        if self.password_required:
            helpers._emit(_LOGGER, "[*] 网页登录方式：账号密码 + 2FA；密码入口不可用时停止")
        self.follow(self.session, chat + "/")
        self.request(self.session, "get", helpers.endpoints.CHATGPT_AUTH_PROVIDERS, label="Web login providers")
        csrf = self.json(self.request(self.session, "get", chat + "/api/auth/csrf", label="Web login CSRF"))
        if not csrf.get("csrfToken") or not helpers._cookie_value(self.session, "__Host-next-auth.csrf-token"):
            raise RuntimeError("web_login_missing_csrf")
        self.did = helpers._cookie_value(self.session, "oai-did") or self.did
        helpers.set_fingerprint_device(self.did)
        self.session.cookies.set("oai-did", self.did, domain=urlparse(helpers.AUTH_BASE).hostname, path="/")
        query = urlencode(
            {
                "prompt": "login",
                "screen_hint": "login_or_signup",
                "login_hint": self.data["email"],
                "ext-oai-did": self.did,
                "auth_session_logging_id": str(uuid.uuid4()),
            }
        )
        signin = self.json(
            self.request(
                self.session,
                "post",
                chat + "/api/auth/signin/openai?" + query,
                label="Web login signin",
                headers={"Origin": chat, "Content-Type": "application/x-www-form-urlencoded"},
                data={"csrfToken": csrf["csrfToken"], "callbackUrl": chat + "/", "json": "true"},
            )
        )
        _, current = self.follow(self.session, signin.get("url") or "")
        current = self.prefer_password_login(current)
        completed = set()
        for _ in range(6):
            self.referer = current
            parsed = urlparse(current)
            if parsed.netloc == urlparse(chat).netloc and parsed.path.rstrip("/") in ("", "/api/auth/callback/openai"):
                self.verify_web_session()
                return
            if parsed.netloc != urlparse(helpers.AUTH_BASE).netloc:
                raise RuntimeError("web_login_unexpected_login_page")
            if helpers._needs_password(current):
                step = "password"
                self.phase = "密码验证"
                if step in completed:
                    raise RuntimeError("web_login_password_not_accepted")
                if self.password_required and not self.is_password_login_page(current):
                    raise RuntimeError("web_login_password_entry_unavailable:unexpected_password_page")
                helpers._emit(_LOGGER, "[*] 网页登录：按服务端要求验证密码")
                response = self.request(
                    self.session,
                    "post",
                    helpers.AUTH_BASE + "/api/accounts/password/verify",
                    label="Web login password",
                    json={"password": self.data["password"]},
                    headers=self.protocol.with_sentinel(
                        helpers._oai_headers(self.did, {"Content-Type": "application/json", "Referer": current}),
                        self.protocol._codex_sentinel(self.session, self.did, flow="password_verify", proxy=self.proxy),
                    ),
                )
                payload = self.json(response)
                helpers._emit(_LOGGER, "[*] 网页登录：密码校验通过，继续服务端要求的验证")
            elif helpers._needs_email_otp(current):
                step = "email_otp"
                self.phase = "邮箱验证"
                if step in completed:
                    raise RuntimeError("web_login_email_code_not_accepted")
                if self.password_required and "password" not in completed:
                    raise RuntimeError("web_login_password_entry_unavailable:email_verification")
                if self.email_input is None:
                    raise RuntimeError("web_login_email_otp_input_required")
                self.send_email_code(current)
                result = helpers.complete_email_otp_impl(
                    self.session,
                    self.data,
                    self.did,
                    current,
                    self.proxy,
                    self.timeout,
                    mailbox_from_data_fn=lambda _: None,
                    poll_email_otp_fn=self.protocol.poll_email_otp,
                    codex_sentinel_fn=self.protocol._codex_sentinel,
                    with_sentinel_fn=self.protocol.with_sentinel,
                    next_url_fn=helpers._next_url,
                    email_otp_input=self.email_input,
                    send_otp=False,
                    include_payload=True,
                )
                if not result.get("ok"):
                    helpers.raise_if_session_circuit_open(self.session)
                    raise RuntimeError(result.get("error") or "web_login_email_otp_failed")
                payload = result["data"]
            elif "/mfa-challenge/" in parsed.path:
                step = "totp"
                if step in completed:
                    raise RuntimeError("web_login_totp_not_accepted")
                payload = {"continue_url": current}
            else:
                raise RuntimeError("web_login_unexpected_login_page")
            completed.add(step)
            self.login_method = self.login_method or step
            next_url, payload = self.complete_mfa(payload)
            _, current = self.follow(self.session, next_url, payload=payload)
        raise RuntimeError("web_login_step_limit")

    @staticmethod
    def is_password_login_page(url):
        parsed = urlparse(url)
        return (
            parsed.scheme == "https"
            and parsed.netloc == urlparse(helpers.AUTH_BASE).netloc
            and parsed.path.rstrip("/").lower() in {"/log-in/password", "/login/password"}
        )

    def prefer_password_login(self, current):
        """Try the transaction's password form before accepting its initial OTP route.

        This runs only once, before credentials are submitted. A subsequent
        email challenge after password/TOTP must still be completed.
        """
        if not helpers._needs_email_otp(current) or not str(self.data.get("password") or "").strip():
            return current
        from ..auth_flow.password_step import _has_password_form

        self.phase = "选择密码登录方式"
        self.referer = current
        parsed = urlparse(current)
        if parsed.netloc != urlparse(helpers.AUTH_BASE).netloc:
            raise RuntimeError("web_login_unexpected_login_page")
        target = parsed._replace(path="/log-in/password", fragment="").geturl()
        helpers._emit(_LOGGER, "[*] 网页登录：优先检查当前会话的密码登录入口")
        response, password_url = self.follow(self.session, target, allowed_statuses=(400, 404, 405))
        status = int(getattr(response, "status_code", 0) or 0)
        password_page = self.is_password_login_page(password_url)
        password_form = _has_password_form(response)
        page_label = "密码登录" if password_page else "邮箱验证" if helpers._needs_email_otp(password_url) else "其他"
        helpers._emit(
            _LOGGER,
            f"[*] 密码入口检查：HTTP {status}，页面={page_label}，HTML 密码表单={'有' if password_form else '无'}",
        )
        # toSub2 identifies an existing login password page by its final URL.
        # In explicit password mode, accept that route even when the form is
        # rendered by JavaScript; the password API must still accept the secret.
        if status == 200 and password_page and (password_form or self.password_required):
            helpers._emit(_LOGGER, "[*] 网页登录：密码入口可用，优先使用账号密码及按需 2FA")
            return password_url
        reason = (
            f"http_{status}"
            if status != 200
            else "password_form_missing"
            if password_page
            else "returned_to_email"
            if helpers._needs_email_otp(password_url)
            else "unexpected_page"
        )
        if self.password_required:
            helpers._emit(_LOGGER, "[网页登录] 密码登录入口不可用，本次任务已停止；尚未提交密码或请求邮箱验证码")
            raise RuntimeError(f"web_login_password_entry_unavailable:{reason}")
        # The password page can redirect straight back to email verification.
        # Restore that page after a rejected/empty sibling form, preserving the
        # transaction query instead of submitting a password to an unknown step.
        helpers._emit(_LOGGER, "[*] 网页登录：未确认可用密码表单，按当前方式继续邮箱验证；不能据此判断账号没有密码")
        _, restored = self.follow(self.session, current)
        return restored

    def send_email_code(self, current):
        from ..auth_flow import otp

        self.phase = "邮箱验证码发送"
        helpers._emit(_LOGGER, "[*] 网页登录：服务端要求邮箱验证，正在请求发送验证码")
        ok, response = otp._send_existing_login_otp(
            self.session, helpers.AUTH_BASE, helpers._oai_headers(self.did), current, self.did
        )
        helpers.raise_if_session_circuit_open(self.session)
        status = int(getattr(response, "status_code", 0) or 0)
        if not ok:
            raise RuntimeError(f"web_login_email_otp_send_failed:{status}")
        helpers._emit(
            _LOGGER,
            f"[*] 网页登录：邮箱验证码请求已受理（HTTP {status}），请等待最新邮件后输入；受理不代表邮件已送达",
        )
        self.phase = "邮箱验证码校验"

    def complete_mfa(self, payload):
        from ..auth_flow import totp

        if totp._is_mfa_challenge_payload(payload):
            self.phase = "2FA 验证"
            helpers._emit(_LOGGER, "[*] 网页登录：按服务端要求验证 2FA")
            sentinel = self.protocol._codex_sentinel(self.session, self.did, flow="password_verify", proxy=self.proxy)
            result = totp._complete_existing_login_totp(
                self.session,
                helpers.AUTH_BASE,
                {},
                payload,
                did=self.did,
                totp_secret=self.data.get("totp_secret", ""),
                sentinel_token=str(sentinel.get("sentinel_token") or ""),
                sentinel_so_token=str(sentinel.get("sentinel_so_token") or ""),
            )
            if not result.get("ok"):
                helpers.raise_if_session_circuit_open(self.session)
                raise RuntimeError(result.get("error") or "web_login_totp_failed")
            payload = result.get("data")
        return totp._response_next_url_from_data(payload, helpers.AUTH_BASE), payload

    def verify_web_session(self):
        self.phase = "网页登录确认"
        body = self.json(
            self.request(
                self.session,
                "get",
                helpers.endpoints.CHATGPT_BASE + "/api/auth/session",
                label="Web login session",
            )
        )
        user = body.get("user") or {}
        email = str(user.get("email") or "").strip().lower() if isinstance(user, dict) else ""
        if not body.get("accessToken") or email != str(self.data["email"]).strip().lower():
            raise RuntimeError("web_login_session_not_confirmed_for_account")
        self.data["device_id"] = self.did

    def select_workspace(self, session, did, current_url, proxy=None):
        from ..transport.http_utils import _is_workspace_interstitial_path

        if not _is_workspace_interstitial_path(urlparse(current_url).path.rstrip("/")):
            return {"ok": False}
        _, final = self.follow(session, current_url, proxy=proxy)
        return {"ok": final != current_url, "url": final}

    def exchange(self, callback_url, authorization, proxy=None):
        self.phase = "令牌交换"
        return helpers.exchange_callback_impl(
            callback_url,
            authorization,
            proxy,
            new_session_fn=self.protocol._new_codex_session,
            request_fn=self.request,
            session=self.session,
        )
