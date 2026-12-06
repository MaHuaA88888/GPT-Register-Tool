"""Exercise Smailr HTTP shaping and the real OTP poller with synthetic mail."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sms_tool.mailbox import poll as mailbox_poll
from sms_tool.providers import ports
from sms_tool.providers.smailr_client import SmailrClient, SmailrError, fetch_messages, poll_otp


_EMAIL = "reader@example.test"
_CODE = "654321"
_RECEIVED = "2026-12-05T12:00:00+00:00"
_BODY_HTML = (
    "<html><head><style>.sample { color: #123456; }</style></head><body>"
    + "<p>Welcome to your account.</p>" * 25
    + '<td style="font-size:32px">&#54;54321</td></body></html>'
)


def _mail(**overrides):
    return {
        "id": "synthetic-message",
        "subject": "ChatGPT verification code",
        "received_at": _RECEIVED,
        "from_addr": "noreply@tm.openai.com",
        "to_addrs": [_EMAIL],
        "body_text": f"Your verification code is {_CODE}",
        **overrides,
    }


def _response(payload, status=200):
    return SimpleNamespace(status_code=status, content=b"json", text=str(payload), json=lambda: payload)


class _Clock:
    now = 1000.0

    def time(self):
        return self.now

    def sleep(self, delay):
        self.now += delay
        assert self.now < 1020, "polling did not finish"


def _poll(mail, *, listed=None, detail_status=200, **kwargs):
    def request(_method, url, **_kwargs):
        if "/mailboxes/" in url:
            return _response({"data": {"mails": [listed if listed is not None else mail]}})
        return _response({"data": mail}, detail_status)

    with (
        patch("sms_tool.providers.smailr_client.curl_requests.request", side_effect=request),
        patch.object(mailbox_poll, "time", _Clock()),
    ):
        return poll_otp(SmailrClient("synthetic-api-key"), "synthetic-mailbox", _EMAIL, timeout=3, **kwargs)


@pytest.mark.parametrize(
    "mail",
    [
        _mail(body_html=_BODY_HTML),
        _mail(body_text="", body_html=_BODY_HTML),
        _mail(body_text="", body_html=_BODY_HTML.replace("&#54;", "6")),
        _mail(body="A short preview without the verification code"),
        _mail(to_addrs=[f'"Example Reader" <{_EMAIL}>']),
        _mail(to_addrs=[{"name": "Example Reader", "address": _EMAIL}]),
        _mail(body_text="", bodyText=f"Your verification code is {_CODE}"),
        _mail(body_text="", bodyHtml=_BODY_HTML),
    ],
    ids=[
        "text-and-html",
        "html-only",
        "html-inline-css",
        "generic-preview",
        "named-recipient",
        "object-recipient",
        "camel-text",
        "camel-html",
    ],
)
def test_visible_code_survives_http_normalization_and_real_poll(mail, capsys, caplog):
    caplog.set_level("INFO", logger="sms_tool.providers.smailr_client")
    assert _poll(mail, subject_keyword="verification code") == _CODE
    output = capsys.readouterr().out
    assert "可用验证码=1" in output
    for secret in (_CODE, _EMAIL, "synthetic-api-key", "synthetic-message", "synthetic-mailbox"):
        assert secret not in output + caplog.text


def test_detail_replaces_list_preview_even_when_body_field_names_differ():
    listed = _mail(body_text="", body="Your previous verification code is 123456")
    detail = _mail()

    def request(_method, url, **_kwargs):
        return _response({"data": [listed] if "/mailboxes/" in url else detail})

    with patch("sms_tool.providers.smailr_client.curl_requests.request", side_effect=request):
        messages = fetch_messages(SmailrClient("synthetic-key"), "synthetic-mailbox", _EMAIL, limit=1)
    assert "123456" not in messages[0]["body"]["content"]
    assert _CODE in messages[0]["body"]["content"]


@pytest.mark.parametrize(
    ("overrides", "kwargs", "reason", "visible_reason"),
    [
        (
            {"received_at": "2026-12-05T11:00:00Z"},
            {"issued_after_unix": int(datetime.fromisoformat(_RECEIVED).timestamp())},
            "before_window",
            "时间过滤=1",
        ),
        ({"to_addrs": ["Other Reader <other@example.test>"]}, {}, "recipient_mismatch", "收件人不匹配=1"),
        ({"from_addr": "noreply@tm1.openai.com"}, {}, "sender_rejected", "发件人过滤=1"),
        ({"body_text": "There is no numeric verification code in this message."}, {}, "no_code", "无可提取验证码=1"),
        ({}, {"excluded_otps": {_CODE}}, "excluded", "已用验证码=1"),
    ],
)
def test_filters_still_reject_wrong_or_stale_mail_and_report_reason(
    overrides, kwargs, reason, visible_reason, capsys, caplog
):
    caplog.set_level("INFO", logger="sms_tool.providers.smailr_client")
    assert _poll(_mail(**overrides), **kwargs) is None
    output = capsys.readouterr().out
    assert visible_reason in output
    observations = [r for r in caplog.records if getattr(r, "event", "") == "smailr_otp_poll_observation"]
    assert len(observations) == 1, "an unchanged inbox must not log on every poll"
    assert observations[0].candidate_reasons[reason] == 1
    if reason == "before_window":
        assert observations[0].latest_before_window_seconds == 3600
    for secret in (_CODE, _EMAIL, "synthetic-api-key", "other@example.test"):
        assert secret not in output + caplog.text


def test_detail_failure_is_visible_and_header_preview_remains_usable(capsys, caplog):
    caplog.set_level("INFO", logger="sms_tool.providers.smailr_client")
    assert _poll(_mail(), detail_status=403) == _CODE
    assert "正文读取失败=1" in capsys.readouterr().out
    record = next(r for r in caplog.records if getattr(r, "event", "") == "smailr_otp_poll_observation")
    assert record.detail_errors == {"http_403": 1}


@pytest.mark.parametrize("payload", ["<html>private response body</html>", {"unknown": []}, {}])
def test_unrecognized_list_response_is_not_silently_treated_as_an_empty_inbox(payload):
    with patch("sms_tool.providers.smailr_client.curl_requests.request", return_value=_response(payload)):
        with pytest.raises(SmailrError, match="not a JSON message list") as caught:
            SmailrClient("synthetic-key").list_mails("synthetic-mailbox")
    assert "private response body" not in str(caught.value)


def test_real_empty_inbox_remains_valid():
    with patch(
        "sms_tool.providers.smailr_client.curl_requests.request", return_value=_response({"data": {"mails": []}})
    ):
        assert SmailrClient("synthetic-key").list_mails("synthetic-mailbox") == []


def test_diagnostic_output_preserves_previously_installed_provider_ports(monkeypatch, capsys):
    rotate = lambda *args, **kwargs: "test rotation"
    dots = lambda: False
    monkeypatch.setattr(ports, "_wired", True)
    monkeypatch.setattr(ports, "_apply_rotation", rotate)
    monkeypatch.setattr(ports, "_progress_dots", dots)
    monkeypatch.setattr(ports, "_emit_output", None)

    assert _poll(_mail()) == _CODE

    assert "可用验证码=1" in capsys.readouterr().out
    assert ports._apply_rotation is rotate
    assert ports._progress_dots is dots
