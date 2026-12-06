"""Drive password -> real TOTP generation -> phone -> OAuth entirely offline."""

import base64
from unittest.mock import Mock, patch

import pytest
import pyotp

from sms_tool.codex import oauth


SECRET = base64.b32encode(b"12345678901234567890").decode()


def response(payload, status=200):
    return Mock(status_code=status, json=lambda: payload, text="{}", headers={})


@pytest.mark.parametrize("password_status,mfa_status", [(200, 200), (401, 200), (200, 401)])
def test_fresh_password_totp_login_only_reaches_phone_after_valid_auth(password_status, mfa_status):
    session = Mock()
    password_url = "https://auth.openai.com/log-in/password"
    phone_url = "https://auth.openai.com/add-phone"
    callback_url = "http://localhost:1455/auth/callback?code=demo&state=test"
    session.post.side_effect = [
        response({"continue_url": password_url}),
        response(
            {
                "continue_url": "https://auth.openai.com/mfa-challenge/factor-1",
                "page": {"type": "mfa_challenge"},
            },
            password_status,
        ),
    ]
    challenges = []

    def mfa_request(_session, method, url, **kwargs):
        challenges.append((url, kwargs["json"]))
        if url.endswith("issue_challenge"):
            return response({})
        return response({"continue_url": phone_url}, mfa_status)

    pool = Mock()
    tokens = {"access_token": "demo-at", "refresh_token": "demo-rt"}
    with (
        patch.object(oauth, "select_auth_fingerprint"),
        patch.object(oauth, "set_fingerprint_device"),
        patch.object(oauth, "_new_codex_session", return_value=session),
        patch.object(oauth, "_new_oauth_request", return_value={"auth_url": "https://auth.openai.com/oauth/authorize"}),
        patch.object(oauth, "_codex_sentinel", return_value={}),
        patch.object(oauth, "_follow_redirects", side_effect=lambda _s, url, **kw: (None, url)),
        patch.object(oauth, "_select_workspace_if_needed", return_value={"ok": False}),
        patch.object(oauth, "_exchange_callback", return_value=tokens),
        patch.object(oauth, "import_cookie_header") as cookie_header,
        patch.object(oauth, "import_cached_auth_cookies") as cached,
        patch.object(
            oauth, "complete_phone_verification", return_value={"ok": True, "next_url": callback_url}
        ) as phone,
        patch("sms_tool.auth_flow.totp.deps.request_with_retry", side_effect=mfa_request),
        patch.object(pyotp.TOTP, "now", lambda self: self.at(59)),
        patch.object(oauth, "_passwordless_login_and_exchange") as email_login,
    ):
        # A context-manager lock is the pool's only requirement in the OAuth layer.
        import threading

        pool.lock = threading.Lock()
        result = oauth.refresh_codex_oauth_session(
            {
                "email": "user@example.test",
                "password": " demo-password ",
                "totp_secret": SECRET,
                "cookie_header": "must-not-use",
                "device_id": "old-device",
            },
            password_login_only=True,
            phone_pool=pool,
            persist=False,
        )
    assert session.post.call_args_list[1].kwargs["json"]["password"] == " demo-password "
    cookie_header.assert_not_called()
    cached.assert_not_called()
    email_login.assert_not_called()
    if password_status != 200 or mfa_status != 200:
        assert result["ok"] is False
        phone.assert_not_called()
    else:
        assert result["ok"] is True and result["tokens"] == tokens
        assert challenges[1][1] == {"type": "totp", "id": "factor-1", "code": "287082"}
        phone.assert_called_once()
        assert phone.call_args.kwargs["phone_pool"] is pool


@pytest.mark.parametrize("stage", ["email_otp", "unknown", "email"])
def test_manual_mode_does_not_fall_back_to_email_login(stage):
    with (
        patch.object(oauth, "_detect_protocol_stage", return_value=stage),
        patch.object(oauth, "_passwordless_login_and_exchange") as email_login,
        patch.object(oauth, "_finish_authorization") as finish,
    ):
        result = oauth._run_protocol_login_stages(
            Mock(),
            {},
            "user@example.test",
            {},
            "did",
            "https://auth.openai.com/email-verification",
            password_login_only=True,
        )
    assert result["ok"] is False
    email_login.assert_not_called()
    finish.assert_not_called()


def test_additional_email_challenge_after_password_is_reported_before_phone():
    session = Mock()
    url = "https://auth.openai.com/email-verification"
    session.post.return_value = response({"continue_url": url})
    with (
        patch.object(oauth, "_codex_sentinel", return_value={}),
        patch.object(oauth, "_follow_redirects", return_value=(None, url)),
        patch.object(oauth, "_complete_email_otp") as email_otp,
        patch.object(oauth, "_finish_authorization") as finish,
    ):
        result = oauth._password_login_and_exchange(
            session,
            {},
            {"password": "demo"},
            "did",
            "https://auth.openai.com/log-in/password",
            allow_email_otp=False,
        )
    assert result["error"] == "password_login_email_otp_required"
    email_otp.assert_not_called()
    finish.assert_not_called()
