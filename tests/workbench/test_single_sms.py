"""Manual SMS input and dispatch; all accounts and responses are synthetic."""

import base64
from argparse import Namespace
from unittest.mock import Mock, patch

import pytest

from sms_tool.commands import one_click
from sms_tool.commands.single_sms_input import load_single_sms_input, parse_single_sms_input


SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize("delimiter", ["---", "----"])
def test_manual_input_preserves_password_and_normalizes_totp(delimiter):
    password = " demo---pass----word "
    grouped = " ".join(SECRET.lower()[i : i + 4] for i in range(0, len(SECRET), 4))
    result = parse_single_sms_input(f"User@example.test{delimiter}{password}----{grouped}")
    assert result == {"email": "user@example.test", "password": password, "totp_secret": SECRET}


@pytest.mark.parametrize(
    "line",
    [
        "",
        "user@example.test---demo----123456",
        "user@example.test---demo----https://example.test/secret",
        "user@example.test----demo",
        f"user@example.test-------{SECRET}",
        f"invalid---demo----{SECRET}",
        f"user@example.test---demo----{SECRET}\nother@example.test---demo----{SECRET}",
    ],
)
def test_invalid_input_does_not_echo_credentials(line):
    with pytest.raises(ValueError) as caught:
        parse_single_sms_input(line)
    assert SECRET not in str(caught.value)
    assert "user@example.test" not in str(caught.value)


def test_file_encoding_errors_are_safe(tmp_path):
    path = tmp_path / "input.txt"
    path.write_bytes(b"private-password\xff")
    with pytest.raises(ValueError, match="UTF-8") as caught:
        load_single_sms_input(str(path))
    assert "private-password" not in str(caught.value)


def arguments(tmp_path):
    path = tmp_path / "input.txt"
    path.write_text(f"user@example.test---manual-password----{SECRET}", encoding="utf-8")
    return Namespace(
        single_sms_file=str(path),
        email=None,
        email_file=None,
        session_file=None,
        chatai_mailbox_file=None,
        mailbox_file=None,
        workers=1,
        phone_source="smsbower",
        phone_send_cooldown=None,
        refresh_timeout=60,
        proxy=None,
    )


def context():
    return one_click.OneClickCommandContext(
        load_mailbox_pool=Mock(side_effect=AssertionError("must not read mailbox pool")),
        max_reuse=lambda args: 1,
        mailbox_snapshot=Mock(),
        persist_failure=Mock(return_value={"persisted": True}),
    )


@pytest.mark.parametrize("manual", [True, False], ids=["single-sms", "one-click-sms"])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_sms_cli_uses_configured_proxy_without_registration_preflight(tmp_path, manual, scheme, capsys):
    from sms_tool import cli

    args = arguments(tmp_path)
    configured_proxy = f"{scheme}://preferred.example.test:8080"
    configured_pool = [configured_proxy, "http://alternative.example.test:8080"]
    args.proxy = configured_proxy
    args.proxy_pool = list(configured_pool)
    if not manual:
        args.single_sms_file = None
        args.email = "user@example.test"

    with (
        patch(
            "sms_tool.commands.registration.preflight_auth_routes",
            side_effect=AssertionError("SMS must not run registration preflight"),
        ) as preflight,
        patch(
            "sms_tool.commands.registration.validate_registration_driver_config",
            side_effect=AssertionError("not a registration"),
        ),
        patch.object(cli, "load_mailbox_pool", side_effect=AssertionError("no explicit mailbox input")),
        patch(
            "sms_tool.session.refresh.load_seed_session",
            return_value=({"email": "user@example.test"}, str(tmp_path / "stored.json")),
        ),
        patch("sms_tool.session.refresh.new_session_path", return_value=str(tmp_path / "single.json")),
        patch("sms_tool.phone.reuse.create_phone_pool", return_value=Mock(phones=[object()], total_capacity=1)) as pool,
        patch("sms_tool.phone.reuse.print_phone_pool_status"),
        patch("sms_tool.codex.oauth.refresh_codex_oauth_session", return_value={"ok": True}) as oauth,
    ):
        cli._one_click_sms(args)
    preflight.assert_not_called()
    pool.assert_called_once()
    oauth.assert_called_once()
    assert oauth.call_args.kwargs["proxy"] == configured_proxy
    assert oauth.call_args.kwargs["phone_pool"] is pool.return_value
    assert args.proxy == configured_proxy and args.proxy_pool == configured_pool
    assert "预检" not in capsys.readouterr().out


def test_desktop_single_sms_requests_manual_input_only_on_challenge(tmp_path, monkeypatch, capsys):
    import json

    monkeypatch.setenv("SMSWORKBENCH_EVENTS", "1")
    args, ctx = arguments(tmp_path), context()
    args.single_sms_email_otp_stdin = True
    with (
        patch("sms_tool.phone.reuse.create_phone_pool", return_value=Mock(phones=[object()], total_capacity=1)),
        patch("sms_tool.phone.reuse.print_phone_pool_status"),
        patch("sms_tool.codex.oauth.refresh_codex_oauth_session", return_value={"ok": True}) as oauth,
        patch.object(one_click, "request_single_sms_email_otp", return_value="001234") as prompt,
    ):
        one_click.one_click_sms(args, ctx)
        prompt.assert_not_called()
        assert oauth.call_args.kwargs["email_otp_input"]() == "001234"
        prompt.assert_called_once()
        assert prompt.call_args.args[0]("a" * 32, 300) is True
    events = [
        json.loads(line.split("@@SMSWORKBENCH_V2@@", 1)[1])
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("@@SMSWORKBENCH_V2@@")
    ]
    event = next(item["payload"] for item in events if item["payload"]["stage"] == "email_otp_input")
    assert event["input_timeout_seconds"] == 300
    assert event["run_id"] == "a" * 32
    assert "code" not in event
    assert "manual-password" not in str(events) and SECRET not in str(events)


@pytest.mark.parametrize("web_login,web_password_login", [(False, False), (True, False), (True, True)])
def test_manual_sms_uses_supplied_credentials_without_selected_accounts(
    tmp_path, capsys, web_login, web_password_login
):
    args, ctx = arguments(tmp_path), context()
    args.single_sms_web_login = web_login
    args.single_sms_web_password_login = web_password_login
    pool = Mock(phones=[object()], total_capacity=1)
    with (
        patch("sms_tool.phone.reuse.create_phone_pool", return_value=pool) as create_pool,
        patch("sms_tool.phone.reuse.print_phone_pool_status"),
        patch("sms_tool.session.refresh.load_seed_session") as seed,
        patch("sms_tool.codex.oauth.refresh_codex_oauth_session", return_value={"ok": True}) as refresh,
    ):
        one_click.one_click_sms(args, ctx)
    seed.assert_not_called()
    data = refresh.call_args.args[0]
    assert data == {"email": "user@example.test", "password": "manual-password", "totp_secret": SECRET}
    assert refresh.call_args.kwargs["password_login_only"] is True
    assert refresh.call_args.kwargs.get("web_login_first", False) is web_login
    assert refresh.call_args.kwargs.get("web_password_login", False) is web_password_login
    assert refresh.call_args.kwargs["force_email_otp_login"] is False
    assert refresh.call_args.kwargs["phone_pool"] is pool
    assert create_pool.call_args.kwargs["max_reuse_count"] == 1
    assert refresh.call_args.kwargs["json_path"].endswith(".json")
    output = capsys.readouterr().out
    assert SECRET not in output and "manual-password" not in output


def test_web_login_mode_cannot_be_applied_to_an_account_batch(tmp_path):
    args = arguments(tmp_path)
    args.single_sms_file = None
    args.single_sms_web_login = True
    args.email = "user@example.test"
    with patch("sms_tool.phone.reuse.create_phone_pool") as pool, pytest.raises(SystemExit) as caught:
        one_click.one_click_sms(args, context())
    assert caught.value.code == 2
    pool.assert_not_called()


def test_explicit_password_mode_cannot_be_used_without_web_login(tmp_path):
    args = arguments(tmp_path)
    args.single_sms_web_password_login = True
    with patch("sms_tool.phone.reuse.create_phone_pool") as pool, pytest.raises(SystemExit) as caught:
        one_click.one_click_sms(args, context())
    assert caught.value.code == 2
    pool.assert_not_called()


@pytest.mark.parametrize(
    "flags",
    [
        ["--single-sms-web-password-login"],
        ["--single-sms-web-login"],
        ["--single-sms-email-otp-stdin"],
        ["--single-sms-file", "input.txt"],
    ],
)
def test_single_sms_cli_rejects_incomplete_mode_arguments(flags):
    from sms_tool.cli import _validate_single_sms_args, build_parser

    parser = build_parser()
    with pytest.raises(SystemExit) as caught:
        _validate_single_sms_args(parser, parser.parse_args(flags))
    assert caught.value.code == 2


def test_single_sms_cli_accepts_password_mode_with_its_required_inputs():
    from sms_tool.cli import _validate_single_sms_args, build_parser

    parser = build_parser()
    args = parser.parse_args(
        [
            "--one-click-sms",
            "--single-sms-file",
            "input.txt",
            "--single-sms-web-login",
            "--single-sms-web-password-login",
        ]
    )
    _validate_single_sms_args(parser, args)
    assert args.single_sms_web_password_login is True


def test_failed_manual_login_preserves_stored_credentials(tmp_path):
    args, ctx = arguments(tmp_path), context()
    stored = {"email": "user@example.test", "password": "saved-password", "totp_secret": "saved-secret"}
    with (
        patch("sms_tool.phone.reuse.create_phone_pool", return_value=Mock(phones=[object()], total_capacity=1)),
        patch("sms_tool.phone.reuse.print_phone_pool_status"),
        patch("sms_tool.session.refresh.load_seed_session", return_value=(stored, "saved.json")),
        patch(
            "sms_tool.codex.oauth.refresh_codex_oauth_session",
            return_value={"ok": False, "error": "password_verify_failed:401"},
        ),
        pytest.raises(SystemExit) as caught,
    ):
        one_click.one_click_sms(args, ctx)
    assert caught.value.code == 3
    assert ctx.persist_failure.call_args.args[:2] == (stored, "saved.json")


@pytest.mark.parametrize("invalid_kind", ["format", "mixed_targets"])
def test_invalid_manual_input_stops_before_phone_pool(tmp_path, invalid_kind):
    args = arguments(tmp_path)
    if invalid_kind == "format":
        from pathlib import Path

        Path(args.single_sms_file).write_text("invalid", encoding="utf-8")
    else:
        args.email = "different@example.test"
    with patch("sms_tool.phone.reuse.create_phone_pool") as pool, pytest.raises(SystemExit) as caught:
        one_click.one_click_sms(args, context())
    assert caught.value.code == 2
    pool.assert_not_called()
