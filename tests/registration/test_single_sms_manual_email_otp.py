"""Manual email verification uses the same OAuth session and gates phone verification."""

import base64
from unittest.mock import Mock, patch

import pytest

from sms_tool.codex import oauth, oauth_helpers


def response(url="", status=200, **extra):
    return Mock(status_code=status, json=lambda: {"continue_url": url, **extra}, text="001234", headers={})


@pytest.mark.parametrize("initial_email", [False, True])
@pytest.mark.parametrize("outcome", ["success", "invalid", "cancelled", "timeout", "send_denied"])
def test_email_challenge_gates_phone_and_never_polls_a_mailbox(initial_email, outcome, capsys):
    session = Mock()
    password_url = "https://auth.openai.com/log-in/password"
    email_url = "https://auth.openai.com/email-verification"
    phone_url = "https://auth.openai.com/add-phone"
    callback = "http://localhost:1455/auth/callback?code=demo&state=state"
    first = response(email_url if initial_email else password_url)
    password = response(email_url)
    validated = response(phone_url, 400 if outcome == "invalid" else 200)
    session.post.side_effect = [first, validated] if initial_email else [first, password, validated]
    manual = Mock(return_value="001234")
    if outcome in {"cancelled", "timeout"}:
        manual.side_effect = RuntimeError("manual_email_otp_" + outcome)
    with (
        patch.object(oauth, "select_auth_fingerprint"),
        patch.object(oauth, "set_fingerprint_device"),
        patch.object(oauth, "_new_codex_session", return_value=session),
        patch.object(oauth, "_new_oauth_request", return_value={"auth_url": "https://auth.openai.com/oauth/authorize"}),
        patch.object(oauth, "_codex_sentinel", return_value={}),
        patch.object(oauth, "_follow_redirects", side_effect=lambda _s, url, **kw: (None, url)),
        patch.object(oauth, "_select_workspace_if_needed", return_value={"ok": False}),
        patch.object(oauth, "_exchange_callback", return_value={"refresh_token": "demo-rt"}),
        patch.object(oauth, "complete_phone_verification", return_value={"ok": True, "next_url": callback}) as phone,
        patch.object(oauth, "_mailbox_from_data", side_effect=AssertionError("manual mode must not read mailbox")),
        patch.object(oauth, "poll_email_otp", side_effect=AssertionError("manual mode must not poll")),
        patch.object(
            oauth_helpers, "request_with_retry", return_value=response(status=403 if outcome == "send_denied" else 200)
        ),
    ):
        result = oauth.refresh_codex_oauth_session(
            {
                "email": "user@example.test",
                "password": " demo ",
                "totp_secret": base64.b32encode(b"1234567890").decode(),
            },
            persist=False,
            password_login_only=True,
            email_otp_input=manual,
        )
    if outcome == "success":
        assert result["ok"] is True
        phone.assert_called_once()
        assert phone.call_args.args[0] is session
    else:
        assert result["ok"] is False
        phone.assert_not_called()
    if outcome in {"success", "invalid"}:
        assert session.post.call_args.kwargs["json"] == {"code": "001234"}
    if outcome == "send_denied":
        manual.assert_not_called()
    assert "001234" not in str(result)
    assert "001234" not in capsys.readouterr().out


def test_email_challenge_after_totp_preserves_password_and_totp_sequence():
    session = Mock()
    email_url = "https://auth.openai.com/email-verification"
    callback = "http://localhost:1455/auth/callback?code=demo&state=state"
    session.post.side_effect = [
        response("https://auth.openai.com/mfa-challenge/factor", page={"type": "mfa_challenge"}),
        response(callback),
    ]
    manual = Mock(return_value="001234")
    with (
        patch.object(oauth, "_codex_sentinel", return_value={}),
        patch.object(oauth, "_follow_redirects", side_effect=lambda _s, url, **kw: (None, url)),
        patch.object(oauth, "_exchange_callback", return_value={"refresh_token": "demo"}),
        patch.object(oauth_helpers, "request_with_retry", return_value=response()),
        patch(
            "sms_tool.auth_flow.totp._complete_existing_login_totp",
            return_value={"ok": True, "data": {"continue_url": email_url}},
        ) as totp,
    ):
        result = oauth._password_login_and_exchange(
            session,
            {},
            {"password": " demo ", "totp_secret": "demo-secret"},
            "did",
            "https://auth.openai.com/log-in/password",
            allow_email_otp=False,
            email_otp_input=manual,
        )
    assert result["ok"] is True
    assert session.post.call_args_list[0].kwargs["json"] == {"password": " demo "}
    assert totp.call_args.kwargs["totp_secret"] == "demo-secret"
    manual.assert_called_once()
