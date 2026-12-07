"""Offline web login -> email/password/TOTP -> OAuth -> SMS scenarios."""

import base64
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest
from requests.cookies import RequestsCookieJar

from sms_tool.codex import oauth, oauth_helpers
from sms_tool.auth_flow import deps
from sms_tool.transport import http_utils

EMAIL = "user@example.test"
SECRET = base64.b32encode(b"12345678901234567890").decode()
AUTH = oauth_helpers.AUTH_BASE
CHAT = oauth_helpers.endpoints.CHATGPT_BASE


class LoginServer:
    def __init__(self, sequence="password_mfa", rejected="", phone_required=True):
        self.sequence, self.rejected, self.phone_required = sequence, rejected, phone_required
        self.rejected_status = 403
        self.cookies = RequestsCookieJar()
        self.close = Mock()
        self.requests = []
        self.state = ""
        self.account_email = EMAIL
        self.selected_accounts = 1
        self.callback_origin = CHAT
        self.token_state = None
        self.phone = Mock(side_effect=self.complete_phone)
        self.password_page_queries = []
        self.email_code_requested = False
        self.web_workspace_payload = None
        self.oauth_workspace_payload = None
        self.workspace_page_payloads = {}
        self.password_page_html = None
        self.password_page_redirect = ""

    def reply(self, url, payload=None, status=200, headers=None, text=None):
        return SimpleNamespace(
            status_code=status,
            url=url,
            headers=headers or {},
            text=json.dumps(payload or {}) if text is None else text,
            json=lambda: payload or {},
        )

    def request(self, session, method, url, **kwargs):
        assert session is self, "the HTTP session must survive every stage"
        path = urlparse(url).path
        self.requests.append((method, path, kwargs))
        if path == self.rejected:
            return self.reply(
                url,
                status=self.rejected_status,
                headers={"cf-mitigated": "challenge"} if self.rejected_status == 403 else {},
            )
        if path == "/":
            return self.reply(url)
        if path == "/api/auth/providers":
            return self.reply(url, {"openai": {}})
        if path == "/api/auth/csrf":
            self.cookies.set("__Host-next-auth.csrf-token", "test-csrf-cookie", domain="chatgpt.com")
            return self.reply(url, {"csrfToken": "test-csrf"})
        if path == "/api/auth/signin/openai":
            assert kwargs["data"]["csrfToken"] == "test-csrf"
            assert parse_qs(urlparse(url).query)["login_hint"] == [EMAIL]
            page = (
                "/email-verification?auth_page=initial-login"
                if self.sequence.startswith("email_")
                else "/log-in/password"
            )
            return self.reply(url, {"url": AUTH + page})
        if path == "/log-in/password":
            self.password_page_queries.append(parse_qs(urlparse(url).query))
            if self.password_page_redirect:
                return self.reply(url, status=302, headers={"Location": self.password_page_redirect})
            if self.password_page_html is not None:
                return self.reply(url, text=self.password_page_html)
            kind = "email" if self.sequence == "email_mfa" else "password"
            return self.reply(url, text=f'<form><input type="{kind}" name="{kind}"></form>')
        if path in ("/email-verification", "/add-phone", "/create-account/password"):
            return self.reply(url)
        if path == "/api/accounts/password/verify":
            assert kwargs["json"]["password"] == " demo-password "
            page = "/email-verification" if self.sequence == "password_email_mfa" else "/mfa-challenge/factor-1"
            return self.reply(url, {"continue_url": AUTH + page})
        if path == "/api/accounts/email-otp/send":
            assert method == "get", "web login must use the existing login OTP dispatch owner"
            self.email_code_requested = True
            return self.reply(
                url, {"continue_url": AUTH + "/email-verification", "page": {"type": "email_otp_verification"}}
            )
        if path == "/api/accounts/email-otp/validate":
            assert self.email_code_requested, "do not accept a code before requesting its delivery"
            assert kwargs["json"]["code"] == "001234"
            if self.sequence == "password_mfa_email":
                return self.reply(
                    url, {"continue_url": self.callback_origin + "/api/auth/callback/openai?code=web&state=web"}
                )
            return self.reply(url, {"continue_url": AUTH + "/mfa-challenge/factor-1"})
        if path == "/api/accounts/mfa/issue_challenge":
            return self.reply(url, status=204)
        if path == "/api/accounts/mfa/verify":
            assert kwargs["json"] == {"type": "totp", "id": "factor-1", "code": "287082"}
            if self.sequence == "password_mfa_email":
                return self.reply(url, {"continue_url": AUTH + "/email-verification"})
            if self.web_workspace_payload is not None:
                return self.reply(url, self.web_workspace_payload)
            return self.reply(
                url, {"continue_url": self.callback_origin + "/api/auth/callback/openai?code=web&state=web"}
            )
        if path == "/api/auth/callback/openai":
            return self.reply(url, status=302, headers={"Location": CHAT + "/"})
        if path == "/api/auth/session":
            return self.reply(url, {"user": {"email": self.account_email}, "accessToken": "test-web-token"})
        if path == "/oauth/authorize":
            self.state = parse_qs(urlparse(url).query)["state"][0]
            return self.reply(url, status=302, headers={"Location": AUTH + "/choose-an-account"})
        if path == "/choose-an-account":
            ids = [f"us_{index:016d}" for index in range(self.selected_accounts)]
            return self.reply(url, text=" ".join(ids))
        if path == "/api/accounts/session/select":
            assert kwargs["json"] == {"session_id": "us_0000000000000000"}
            if self.oauth_workspace_payload is not None:
                return self.reply(url, self.oauth_workspace_payload)
            return self.reply(
                url, {"continue_url": AUTH + ("/add-phone" if self.phone_required else "/workspace?auth_page=test")}
            )
        if path in ("/workspace", "/consent"):
            phase = "oauth" if self.state else "web"
            return self.reply(url, self.workspace_page_payloads.get(phase, {"workspace_id": "test-workspace"}))
        if path == "/api/accounts/workspace/select":
            if not self.state:
                return self.reply(
                    url, {"continue_url": self.callback_origin + "/api/auth/callback/openai?code=web&state=web"}
                )
            state = self.token_state if self.token_state is not None else self.state
            return self.reply(url, {"continue_url": oauth.REDIRECT_URI + "?code=test&state=" + state})
        if path == "/oauth/token":
            assert kwargs["data"]["code"] == "test"
            assert kwargs["data"]["code_verifier"]
            return self.reply(url, {"access_token": "test-at", "refresh_token": "test-rt"})
        raise AssertionError(f"Unexpected request: {method} {path}")

    def post(self, url, **kwargs):
        return self.request(self, "post", url, **kwargs)

    def complete_phone(self, session, did, url, **kwargs):
        assert session is self
        assert self.state, "OAuth must have started before renting a number"
        return {"ok": True, "next_url": AUTH + "/workspace?auth_page=test"}


def run(server, monkeypatch, email_input=None, *, phone_probe_only=False, password_required=False):
    import pyotp

    new_session = Mock(return_value=server)
    monkeypatch.setattr(oauth, "_new_codex_session", new_session)
    monkeypatch.setattr(oauth, "select_auth_fingerprint", lambda **kw: None)
    monkeypatch.setattr(oauth_helpers, "set_fingerprint_device", lambda *_: None)
    monkeypatch.setattr(oauth, "_codex_sentinel", lambda *a, **kw: {})
    monkeypatch.setattr(oauth_helpers, "request_with_retry", server.request)
    monkeypatch.setattr(http_utils, "request_with_retry", server.request)
    monkeypatch.setattr(deps, "request_with_retry", server.request)
    monkeypatch.setattr(oauth, "complete_phone_verification", server.phone)
    monkeypatch.setattr(oauth, "import_cookie_header", Mock(side_effect=AssertionError("no saved cookies")))
    monkeypatch.setattr(oauth, "import_cached_auth_cookies", Mock(side_effect=AssertionError("no cached cookies")))
    monkeypatch.setattr(pyotp.TOTP, "now", lambda self: self.at(59))
    pool = SimpleNamespace(lock=threading.Lock())
    result = oauth.refresh_codex_oauth_session(
        {"email": EMAIL, "password": " demo-password ", "totp_secret": SECRET, "cookie_header": "unused"},
        proxy="http://proxy.example.test:8080",
        password_login_only=True,
        web_login_first=True,
        web_password_login=password_required,
        email_otp_input=email_input,
        phone_pool=pool,
        persist=False,
        phone_probe_only=phone_probe_only,
    )
    new_session.assert_called_once()
    assert new_session.call_args.kwargs["proxy"] == "http://proxy.example.test:8080"
    server.close.assert_called_once()
    return result


@pytest.mark.parametrize(
    "sequence", ["password_mfa", "email_mfa", "email_password_mfa", "password_email_mfa", "password_mfa_email"]
)
@pytest.mark.parametrize("phone_required", [True, False])
def test_login_finishes_before_oauth_and_reuses_session_through_sms(sequence, phone_required, monkeypatch, capsys):
    server = LoginServer(sequence=sequence, phone_required=phone_required)

    def input_code():
        assert server.email_code_requested, "request delivery before displaying the code dialog"
        return "001234"

    prompt = Mock(side_effect=input_code)
    result = run(server, monkeypatch, prompt)
    assert result["ok"] is True and result["tokens"]["refresh_token"] == "test-rt"
    paths = [path for _, path, _ in server.requests]
    assert paths.index("/api/auth/session") < paths.index("/oauth/authorize")
    assert paths.index("/api/accounts/mfa/verify") < paths.index("/oauth/authorize")
    assert "/api/auth/callback/openai" in paths, "web callback must be followed, not exchanged as a Codex code"
    needs_email = sequence not in {"password_mfa", "email_password_mfa"}
    assert paths.count("/api/accounts/email-otp/send") == int(needs_email)
    assert prompt.call_count == int(needs_email)
    assert paths.count("/api/accounts/password/verify") == (0 if sequence == "email_mfa" else 1)
    if sequence == "email_password_mfa":
        assert server.password_page_queries == [{"auth_page": ["initial-login"]}]
        assert result["login_method"] == "password"
    assert server.phone.call_count == int(phone_required)
    assert result["login_stage"] == "web_login"
    output = capsys.readouterr().out
    for private in (SECRET, "demo-password", "001234", "287082", "test-web-token"):
        assert private not in output


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/api/auth/csrf",
        "/api/auth/signin/openai",
        "/api/accounts/password/verify",
        "/api/accounts/mfa/verify",
        "/oauth/authorize",
        "/api/accounts/session/select",
    ],
)
def test_rejected_navigation_or_validation_stops_before_sms(path, monkeypatch):
    server = LoginServer(rejected=path)
    result = run(server, monkeypatch)
    assert result["ok"] is False
    server.phone.assert_not_called()
    assert "/oauth/token" not in [p for _, p, _ in server.requests]
    assert sum(p == path for _, p, _ in server.requests) == 1


def test_email_cancellation_stops_before_oauth_and_phone(monkeypatch):
    server = LoginServer(sequence="email_mfa")
    prompt = Mock(side_effect=RuntimeError("manual_email_otp_cancelled"))
    result = run(server, monkeypatch, prompt)
    assert result["error"] == "manual_email_otp_cancelled"
    server.phone.assert_not_called()
    assert "/oauth/authorize" not in [p for _, p, _ in server.requests]


@pytest.mark.parametrize("condition", ["other_account", "multiple_sessions", "external_redirect"])
def test_wrong_account_ambiguous_selection_and_external_redirect_are_not_used(condition, monkeypatch):
    server = LoginServer()
    if condition == "other_account":
        server.account_email = "other@example.test"
    elif condition == "multiple_sessions":
        server.selected_accounts = 2
    else:
        server.callback_origin = "https://unrelated.example.test"
    result = run(server, monkeypatch)
    assert result["ok"] is False
    server.phone.assert_not_called()
    assert "/oauth/token" not in [p for _, p, _ in server.requests]


def test_wrong_oauth_state_is_rejected_before_token_exchange(monkeypatch):
    server = LoginServer(phone_required=False)
    server.token_state = "wrong-state"
    result = run(server, monkeypatch)
    assert result["error"] == "oauth_state_mismatch"
    assert "/oauth/token" not in [p for _, p, _ in server.requests]


def test_probe_only_cannot_rent_a_phone_even_in_web_login_mode(monkeypatch):
    server = LoginServer()
    result = run(server, monkeypatch, phone_probe_only=True)
    assert result["error"] == "add_phone_required"
    server.phone.assert_not_called()


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_failed_email_dispatch_never_prompts_or_submits_a_code(status, monkeypatch):
    server = LoginServer(sequence="email_mfa", rejected="/api/accounts/email-otp/send")
    server.rejected_status = status
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt)
    assert result["error"] == f"web_login_email_otp_send_failed:{status}"
    prompt.assert_not_called()
    server.phone.assert_not_called()
    assert "/api/accounts/email-otp/validate" not in [p for _, p, _ in server.requests]


@pytest.mark.parametrize("status", [400, 404, 405])
def test_unavailable_password_endpoint_returns_to_required_email_verification(status, monkeypatch):
    server = LoginServer(sequence="email_password_mfa", rejected="/log-in/password")
    server.rejected_status = status
    result = run(server, monkeypatch, Mock(return_value="001234"))
    assert result["ok"] is True
    assert server.email_code_requested
    assert "/api/accounts/password/verify" not in [p for _, p, _ in server.requests]


@pytest.mark.parametrize("path,status", [("/api/accounts/password/verify", 401), ("/log-in/password", 403)])
def test_rejected_password_or_access_denial_does_not_fall_back_to_email(path, status, monkeypatch):
    server = LoginServer(sequence="email_password_mfa", rejected=path)
    server.rejected_status = status
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt)
    assert result["ok"] is False
    assert not server.email_code_requested
    prompt.assert_not_called()
    server.phone.assert_not_called()


@pytest.mark.parametrize("sequence", ["password_mfa", "email_mfa"])
@pytest.mark.parametrize("phone_required", [True, False])
def test_workspace_list_in_mfa_response_survives_empty_workspace_page(sequence, phone_required, monkeypatch, capsys):
    server = LoginServer(sequence=sequence, phone_required=phone_required)
    server.web_workspace_payload = {
        "continue_url": AUTH + "/workspace?auth_page=after-mfa",
        "page": {"type": "workspace"},
        "oai-client-auth-session": {"workspaces": [{"kind": "personal", "id": "web-workspace"}]},
        "private_field": "response-must-not-be-logged",
    }
    server.workspace_page_payloads["web"] = {}
    result = run(server, monkeypatch, Mock(return_value="001234"))
    assert result["ok"] is True
    paths = [path for _, path, _ in server.requests]
    workspace_index = paths.index("/api/accounts/workspace/select")
    assert paths.index("/api/accounts/mfa/verify") < workspace_index < paths.index("/api/auth/session")
    assert server.requests[workspace_index][2]["json"] == {"workspace_id": "web-workspace"}
    assert server.phone.call_count == int(phone_required)
    assert "response-must-not-be-logged" not in capsys.readouterr().out


def test_workspace_list_in_account_selection_response_survives_empty_consent_page(monkeypatch):
    server = LoginServer(phone_required=False)
    server.oauth_workspace_payload = {
        "continue_url": AUTH + "/consent?auth_page=after-account-selection",
        "oai-client-auth-session": {"workspaces": [{"kind": "personal", "id": "oauth-workspace"}]},
    }
    server.workspace_page_payloads["oauth"] = {}
    result = run(server, monkeypatch)
    assert result["ok"] is True
    selected = [kw["json"] for _, path, kw in server.requests if path == "/api/accounts/workspace/select"]
    assert selected == [{"workspace_id": "oauth-workspace"}]
    server.phone.assert_not_called()


def test_missing_workspace_stops_without_guessing_from_other_ids(monkeypatch):
    server = LoginServer()
    server.web_workspace_payload = {
        "continue_url": AUTH + "/workspace",
        "page": {"type": "workspace"},
        "oai-client-auth-session": {"workspaces": [], "session_id": "not-a-workspace", "id": "not-a-workspace"},
    }
    server.workspace_page_payloads["web"] = {}
    result = run(server, monkeypatch)
    assert result["error"] == "web_login_workspace_selection_required"
    paths = [path for _, path, _ in server.requests]
    assert "/api/accounts/workspace/select" not in paths
    assert "/oauth/authorize" not in paths
    server.phone.assert_not_called()


@pytest.mark.parametrize("status", [403, 429, 500])
def test_workspace_selection_rejection_stops_before_oauth_and_sms(status, monkeypatch):
    server = LoginServer(rejected="/api/accounts/workspace/select")
    server.rejected_status = status
    server.web_workspace_payload = {
        "continue_url": AUTH + "/workspace",
        "oai-client-auth-session": {"workspaces": [{"id": "web-workspace"}]},
    }
    server.workspace_page_payloads["web"] = {}
    result = run(server, monkeypatch)
    assert result["ok"] is False
    paths = [path for _, path, _ in server.requests]
    assert paths.count("/api/accounts/workspace/select") == 1
    assert "/oauth/authorize" not in paths
    server.phone.assert_not_called()


def test_web_workspace_payload_is_not_reused_for_a_later_oauth_transaction(monkeypatch):
    server = LoginServer(phone_required=False)
    server.web_workspace_payload = {
        "continue_url": AUTH + "/workspace",
        "oai-client-auth-session": {"workspaces": [{"id": "web-workspace"}]},
    }
    server.workspace_page_payloads = {"web": {}, "oauth": {}}
    result = run(server, monkeypatch)
    assert result["error"] == "web_login_workspace_selection_required"
    paths = [path for _, path, _ in server.requests]
    assert paths.count("/api/accounts/workspace/select") == 1
    assert "/oauth/authorize" in paths
    assert "/oauth/token" not in paths
    server.phone.assert_not_called()


@pytest.mark.parametrize("password_required", [False, True])
def test_explicit_password_mode_accepts_dynamic_password_page_without_html_form(password_required, monkeypatch, capsys):
    server = LoginServer(sequence="email_password_mfa")
    server.password_page_html = '<html><div id="root"></div><script src="/assets/login.js"></script></html>'
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt, password_required=password_required)
    assert result["ok"] is True
    paths = [path for _, path, _ in server.requests]
    assert paths.count("/api/accounts/password/verify") == int(password_required)
    assert paths.count("/api/accounts/email-otp/send") == int(not password_required)
    assert prompt.call_count == int(not password_required)
    assert result["login_method"] == ("password" if password_required else "email_otp")
    assert server.password_page_queries == [{"auth_page": ["initial-login"]}]
    output = capsys.readouterr().out
    assert "HTTP 200，页面=密码登录，HTML 密码表单=无" in output
    for private in (SECRET, "demo-password", EMAIL, "initial-login", "001234"):
        assert private not in output


@pytest.mark.parametrize("status", [400, 404, 405])
def test_explicit_password_mode_stops_when_entry_is_unavailable(status, monkeypatch):
    server = LoginServer(sequence="email_password_mfa", rejected="/log-in/password")
    server.rejected_status = status
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt, password_required=True)
    assert result["error"] == f"web_login_password_entry_unavailable:http_{status}"
    paths = [path for _, path, _ in server.requests]
    assert "/api/accounts/password/verify" not in paths
    assert "/api/accounts/email-otp/send" not in paths
    prompt.assert_not_called()
    server.phone.assert_not_called()


@pytest.mark.parametrize("redirect", ["/email-verification", "/create-account/password"])
def test_explicit_password_mode_does_not_submit_to_a_different_login_step(redirect, monkeypatch):
    server = LoginServer(sequence="email_password_mfa")
    server.password_page_redirect = AUTH + redirect
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt, password_required=True)
    assert result["error"].startswith("web_login_password_entry_unavailable:")
    paths = [path for _, path, _ in server.requests]
    assert "/api/accounts/password/verify" not in paths
    assert "/api/accounts/email-otp/send" not in paths
    prompt.assert_not_called()
    server.phone.assert_not_called()


@pytest.mark.parametrize("sequence", ["password_mfa", "password_email_mfa", "password_mfa_email"])
def test_explicit_password_mode_still_completes_server_requested_followup_checks(sequence, monkeypatch):
    server = LoginServer(sequence=sequence)
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt, password_required=True)
    assert result["ok"] is True
    paths = [path for _, path, _ in server.requests]
    assert paths.count("/api/accounts/password/verify") == 1
    assert paths.count("/api/accounts/mfa/verify") == 1
    if sequence != "password_mfa":
        assert paths.index("/api/accounts/password/verify") < paths.index("/api/accounts/email-otp/send")
    assert prompt.call_count == int(sequence != "password_mfa")
    server.phone.assert_called_once()


@pytest.mark.parametrize(
    "path,status", [("/api/accounts/password/verify", 401), ("/log-in/password", 403), ("/log-in/password", 429)]
)
def test_explicit_password_mode_stops_on_rejection_without_email_fallback(path, status, monkeypatch):
    server = LoginServer(sequence="email_password_mfa", rejected=path)
    server.rejected_status = status
    prompt = Mock(return_value="001234")
    result = run(server, monkeypatch, prompt, password_required=True)
    assert result["ok"] is False
    assert not server.email_code_requested
    assert sum(p == path for _, p, _ in server.requests) == 1
    prompt.assert_not_called()
    server.phone.assert_not_called()


def test_password_mode_requires_web_login_before_starting_a_session(monkeypatch):
    new_session = Mock()
    monkeypatch.setattr(oauth, "_new_codex_session", new_session)
    result = oauth.collect_codex_oauth_tokens({"email": EMAIL}, web_password_login=True)
    assert result["error"] == "web_password_login_requires_web_login"
    new_session.assert_not_called()
