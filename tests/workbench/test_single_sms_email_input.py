"""The desktop reply must be bounded, match the request, and never enter output."""

import io
import json
import threading
from unittest.mock import Mock, patch

import pytest

from sms_tool.commands.single_sms_input import request_single_sms_email_otp


@pytest.mark.parametrize(
    "status,code,error",
    [
        ("submitted", "001234", None),
        ("cancelled", None, "cancelled"),
        ("timeout", None, "timeout"),
        ("submitted", "１２３４５６", "invalid_response"),
        ("submitted", "12345", "invalid_response"),
    ],
)
def test_request_reply_validation(status, code, error, monkeypatch, capsys):
    def emit(request_id, seconds):
        assert seconds == 300
        monkeypatch.setattr(
            "sys.stdin", io.StringIO(json.dumps({"request_id": request_id, "status": status, "code": code}) + "\n")
        )
        return True

    if error:
        with pytest.raises(RuntimeError, match="^manual_email_otp_" + error + "$"):
            request_single_sms_email_otp(emit)
    else:
        assert request_single_sms_email_otp(emit) == code
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "line,error",
    [
        ("", "cancelled"),
        ('{"request_id":"other","code":"001234"}', "invalid_response"),
        ("private-invalid-json", "invalid_response"),
        ("x" * 5000, "invalid_response"),
    ],
)
def test_bad_or_stale_response_cannot_advance(line, error, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(line))
    with pytest.raises(RuntimeError, match="^manual_email_otp_" + error + "$"):
        request_single_sms_email_otp(lambda *_: True)


def test_missing_host_never_waits_for_input():
    with patch("sys.stdin", new=Mock()) as stdin, pytest.raises(RuntimeError, match="input_unavailable"):
        request_single_sms_email_otp(lambda *_: False)
    stdin.readline.assert_not_called()


def test_no_response_times_out_without_leaving_a_blocking_worker(monkeypatch):
    released = threading.Event()
    ended = threading.Event()

    def readline(_):
        released.wait(2)
        ended.set()
        return ""

    monkeypatch.setattr("sys.stdin", Mock(readline=readline))
    try:
        with pytest.raises(RuntimeError, match="manual_email_otp_timeout"):
            request_single_sms_email_otp(lambda *_: True, timeout=0.01)
    finally:
        released.set()
        assert ended.wait(2)
