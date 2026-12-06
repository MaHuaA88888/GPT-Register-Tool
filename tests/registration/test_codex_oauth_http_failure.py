"""A rejected OAuth landing page must never advance to password/TOTP/SMS."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sms_tool.codex import oauth, oauth_helpers
from sms_tool.transport import http_client


def _response(status, *, headers=None, text="private-response-body"):
    return SimpleNamespace(status_code=status, headers=headers or {}, text=text, content=text.encode())


class _Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.get_calls = []
        self.post = Mock(side_effect=AssertionError("must not submit identity after HTTP rejection"))

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return next(self.responses)


@pytest.mark.parametrize("status,retry_after", [(403, 900), (429, 300)])
@pytest.mark.parametrize("has_challenge_header", [False, True])
def test_initial_rejection_stops_before_identity_password_totp_or_phone(
    status, retry_after, has_challenge_header, capsys, caplog
):
    caplog.set_level("INFO", logger="sms_tool.codex.oauth_helpers")
    headers = {"Content-Type": "text/html"}
    if has_challenge_header:
        headers["cf-mitigated"] = "challenge"
    session = _Session([_response(status, headers=headers)])
    with (
        patch.object(oauth, "select_auth_fingerprint"),
        patch.object(oauth, "_new_codex_session", return_value=session),
        patch.object(oauth, "_codex_sentinel") as sentinel,
        patch.object(oauth, "complete_phone_verification") as phone,
        patch.object(
            oauth,
            "_new_oauth_request",
            return_value={
                "auth_url": "https://auth.openai.com/oauth/authorize?state=private-state&login_hint=reader@example.test"
            },
        ),
        patch.object(http_client.time, "time", return_value=1000.0),
    ):
        result = oauth.collect_codex_oauth_tokens(
            {"email": "reader@example.test", "password": "private-password"},
            password_login_only=True,
        )
        with pytest.raises(http_client.SessionCircuitOpen):
            http_client.request_with_retry(session, "get", "https://auth.openai.com/oauth/authorize")
    assert result["ok"] is False
    assert result["error"].startswith(f"session_circuit_open:http_{status}:retry_after={retry_after}s")
    assert len(session.get_calls) == 1
    session.post.assert_not_called()
    sentinel.assert_not_called()
    phone.assert_not_called()
    output = capsys.readouterr().out + caplog.text
    assert "OAuth 访问失败" in output
    assert "state invalid" not in output
    for secret in ("private-response-body", "private-state", "reader@example.test", "private-password"):
        assert secret not in output + str(result)
    record = next(r for r in caplog.records if getattr(r, "event", "") == "oauth_redirect_rejected")
    assert record.cf_challenge_header == has_challenge_header
    assert record.response_kind == "html"


def test_rejection_after_redirect_honors_server_retry_after(caplog):
    caplog.set_level("INFO", logger="sms_tool.codex.oauth_helpers")
    session = _Session(
        [
            _response(302, headers={"Location": "/log-in"}),
            _response(403, headers={"Retry-After": "47", "content-type": "application/json"}),
        ]
    )
    with patch.object(http_client.time, "time", return_value=1000.0):
        with pytest.raises(http_client.SessionCircuitOpen) as caught:
            oauth._follow_redirects(session, "https://auth.openai.com/oauth/authorize")
    assert caught.value.retry_after == 47
    assert len(session.get_calls) == 2
    session.post.assert_not_called()
    record = next(r for r in caplog.records if getattr(r, "event", "") == "oauth_redirect_rejected")
    assert record.response_kind == "json"


def test_injected_request_without_circuit_still_cannot_turn_rejection_into_login_page():
    request = Mock(return_value=_response(403))
    with pytest.raises(RuntimeError, match="oauth_redirect_failed:http_403"):
        oauth_helpers.follow_redirects_impl(
            SimpleNamespace(), "https://auth.openai.com/oauth/authorize", 18, request_fn=request
        )
    request.assert_called_once()


def test_successful_callback_redirect_does_not_request_local_callback():
    callback = "http://localhost:1455/auth/callback?code=synthetic-code&state=synthetic-state"
    response = _response(302, headers={"Location": callback})
    session = _Session([response])
    actual_response, final_url = oauth._follow_redirects(session, "https://auth.openai.com/oauth/authorize")
    assert actual_response is response
    assert final_url == callback
    assert len(session.get_calls) == 1
