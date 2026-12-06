"""The icloud-mail OTP endpoint rejects legacy HTML listing parameters."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from sms_tool.mailbox.mail_otp import email_otp_candidate
from sms_tool.mailbox.types import MailboxAccount
from sms_tool.providers import mailbox_icloud_url as provider


@pytest.mark.parametrize("snapshot", [False, True], ids=["read", "baseline"])
@pytest.mark.parametrize("shape", ["object", "array", "empty"])
def test_otp_api_keeps_signed_url_and_filters_unchanged(snapshot, shape):
    url = (
        "https://mail.example.test/api/v1/otp?token=synthetic%2Ftoken%2Bvalue"
        "&after=2026-12-06T10%3A00%3A00%2B08%3A00&keyword=ChatGPT&latest=true&wait_seconds=10"
    )
    mailbox = MailboxAccount(email="test@icloud.com", provider="icloud_url", token=url)
    record = {"otp": "876543", "time": "2026-12-06T10:01:00+08:00"}
    payload = record if shape == "object" else ([record] if shape == "array" else [])

    def strict_endpoint(request_url, **kwargs):
        # Mirror the upstream request boundary, not just its JSON response:
        # parseOTPQueryModifiers returns HTTP 400 for an unknown query key.
        query = parse_qs(urlsplit(request_url).query)
        if set(query) - {"token", "after", "keyword", "latest", "wait_seconds"}:
            return SimpleNamespace(status_code=400, text='{"error":"unsupported parameter"}')
        assert request_url == url
        assert "Authorization" not in kwargs["headers"]
        return SimpleNamespace(status_code=200, text=json.dumps(payload))

    fetch = provider.snapshot_icloud_url_messages if snapshot else provider.fetch_icloud_url_messages
    with patch.object(provider.curl_requests, "get", side_effect=strict_endpoint) as get:
        messages = fetch(mailbox, limit=25)
    get.assert_called_once()
    if shape == "empty":
        assert messages == []
    else:
        assert len(messages) == 1
        candidate = email_otp_candidate(mailbox, messages[0], keyword="login code")
        assert candidate and candidate["otp"] == record["otp"]


def test_otp_api_does_not_use_native_html_url_rewriter():
    url = "https://mail.example.test/mail/api/v1/otp/?token=synthetic-token"
    mailbox = MailboxAccount(email="test@icloud.com", provider="icloud_url", token=url)
    legacy_native = Mock(side_effect=AssertionError("HTML n parameter is not valid for the OTP API"))
    with (
        patch.object(provider, "_NATIVE_WITH_MESSAGE_LIMIT", legacy_native),
        patch.object(provider.curl_requests, "get", return_value=SimpleNamespace(status_code=200, text="[]")) as get,
    ):
        assert provider.fetch_icloud_url_messages(mailbox) == []
    legacy_native.assert_not_called()
    assert get.call_args.args[0] == url


@pytest.mark.parametrize("proxy", [None, "http://test-user:test-password@proxy.example.test:8080"])
def test_timeout_diagnostic_reports_explicit_proxy_without_credentials(proxy):
    url = "https://mail.example.test/api/v1/otp?token=private-test-token"
    error = provider.curl_requests.exceptions.Timeout(f"failed {url}; proxy={proxy}", code=28)
    with patch.object(provider.curl_requests, "get", side_effect=error) as get:
        with pytest.raises(RuntimeError, match="iCloud OTP URL request failed: Timeout") as caught:
            provider._request(url, proxy=proxy)
    message = str(caught.value)
    assert f"request_timeout={get.call_args.kwargs['timeout']}s" in message
    assert f"explicit_proxy={'yes' if proxy else 'no'}" in message
    assert "private-test-token" not in message and "test-password" not in message
    assert "mail.example.test" not in message and "proxy.example.test" not in message
