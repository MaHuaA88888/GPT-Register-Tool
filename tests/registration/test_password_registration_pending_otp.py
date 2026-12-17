"""A pending dispatch flag must not discard a delivered password-signup OTP."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sms_tool.registration.handlers import RegistrationAbort, RegistrationEmailWorkflow
from sms_tool.registration.state import RegistrationStateMachine


def _workflow(*, server_mode="[REDACTED](len=10)", register_status=200, code="123456"):
    ops = Mock()
    ops._is_signup_password_step.return_value = False
    ops._email_otp_send_url.return_value = "https://auth.example.test/email-otp/send"
    ops._follow_continue_url.return_value = SimpleNamespace(status_code=200)
    ops._fetch_client_auth_session_dump.return_value = {
        "client_auth_session_keys": ["email_verification_mode", "passwordless_email_otp_send_pending"],
        "signals": {
            "client_auth_session.email_verification_mode": server_mode,
            "client_auth_session.passwordless_email_otp_send_pending": True,
        },
    }
    ops.otp_poll.poll.return_value = code
    ops._validate_email_otp.return_value = (True, {"continue_url": "https://auth.example.test/about-you"})
    ops._is_wrong_email_otp_code.return_value = False
    workflow = RegistrationEmailWorkflow(
        RegistrationStateMachine(lambda *_: None),
        operations=ops,
        config={"email_registration": {"otp_timeout": 45}},
    )
    workflow.runtime.registration_mode = "password"
    workflow.runtime.reg_response = SimpleNamespace(status_code=register_status) if register_status else None
    workflow.runtime.resources.mailbox_service = Mock()
    workflow.runtime.mailbox = SimpleNamespace(provider="remail")
    return workflow, ops


@pytest.mark.parametrize("server_mode", ["[REDACTED](len=10)", "login_challenge"])
def test_accepted_password_signup_reads_and_validates_delivered_otp_despite_pending(server_mode):
    workflow, ops = _workflow(server_mode=server_mode)

    workflow.send_email_otp()
    workflow.wait_email_otp()
    workflow.validate_email_otp()

    ops.otp_poll.poll.assert_called_once()
    assert ops.otp_poll.poll.call_args.kwargs["timeout"] == 45
    assert ops.otp_poll.poll.call_args.kwargs["issued_after_unix"] == workflow.runtime.otp_issued_after
    assert workflow.runtime.otp_issued_after > 0
    ops._validate_email_otp.assert_called_once()
    assert ops._validate_email_otp.call_args.args[3] == "123456"
    assert workflow.runtime.otp_send_dump["signals"]["client_auth_session.passwordless_email_otp_send_pending"] is True


def test_pending_password_signup_reports_poll_timeout_only_after_reading_the_mailbox():
    workflow, ops = _workflow(code="")
    workflow.send_email_otp()

    with pytest.raises(RegistrationAbort, match="^email_otp_poll_timeout$"):
        workflow.wait_email_otp()

    ops.otp_poll.poll.assert_called_once()
    assert ops.otp_poll.poll.call_args.kwargs["timeout"] == 45
    ops._validate_email_otp.assert_not_called()


def test_pending_password_signup_still_requires_server_otp_validation():
    workflow, ops = _workflow()
    ops._validate_email_otp.return_value = (False, {"error": {"code": "invalid_state"}})
    workflow.send_email_otp()
    workflow.wait_email_otp()

    with pytest.raises(RegistrationAbort, match="email_otp_validate:"):
        workflow.validate_email_otp()

    ops._validate_email_otp.assert_called_once()


@pytest.mark.parametrize("server_mode", ["passwordless_signup", "passwordless_login"])
def test_accepted_password_signup_still_stops_on_confirmed_transaction_mismatch(server_mode):
    workflow, ops = _workflow(server_mode=server_mode)
    workflow.send_email_otp()

    with pytest.raises(RegistrationAbort, match="^email_otp_send_stuck:arm_mismatch$"):
        workflow.wait_email_otp()

    ops.otp_poll.poll.assert_not_called()


@pytest.mark.parametrize("register_status", [None, 400])
def test_pending_send_without_accepted_password_signup_keeps_existing_guard(register_status):
    workflow, ops = _workflow(register_status=register_status)
    workflow.runtime.otp_send_dump = ops._fetch_client_auth_session_dump.return_value

    with pytest.raises(RegistrationAbort, match="^email_otp_send_stuck$"):
        workflow.wait_email_otp()

    ops.otp_poll.poll.assert_not_called()


def test_failed_send_does_not_reach_mailbox_polling():
    workflow, ops = _workflow()
    ops._follow_continue_url.return_value = SimpleNamespace(status_code=429)

    with pytest.raises(RegistrationAbort, match="^email_otp_send_failed:429$"):
        workflow.send_email_otp()

    ops.otp_poll.poll.assert_not_called()
