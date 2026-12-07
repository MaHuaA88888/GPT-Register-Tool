"""Mailbox direct mode is independent of registration and environment proxies."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from sms_tool.config import ConfigError, runtime_config_scope, validate_config
from sms_tool.mailbox import router
from sms_tool.mailbox.service import MailboxService
from sms_tool.mailbox.types import MailboxAccount
from sms_tool.providers import cfworker_client, mailbox_gmail, mailbox_graph, mailbox_remail
from sms_tool.providers.smailr_client import SmailrClient
from sms_tool.proxy.routing import legacy_mailbox_proxy_candidates, proxy_pool_for


def config(enabled=True, proxy="http://proxy.example.test:8080"):
    return {
        "chatgpt": {"auth_base_url": "https://auth.example.test", "chat_base_url": "https://chat.example.test"},
        "email_registration": {"mailbox_proxy_enabled": enabled},
        "mailbox_proxy": proxy,
        "mailbox_proxy_pool": [proxy],
        "proxy": {"registration": proxy, "default": proxy, "lanes": {"mailbox": {"pool": [proxy]}}},
    }


@pytest.mark.parametrize("enabled", [False, True])
def test_switch_overrides_mailbox_routes_but_preserves_registration(enabled):
    cfg = config(enabled)
    operation = "http://registration.example.test:8080"
    with runtime_config_scope(cfg):
        assert router.resolve_mailbox_proxy(operation) == (cfg["mailbox_proxy"] if enabled else "")
        expected = [cfg["mailbox_proxy"], operation] if enabled else [""]
        assert router.mailbox_proxy_candidates(operation) == expected
        assert legacy_mailbox_proxy_candidates(cfg, operation_proxy=operation) == expected
        assert proxy_pool_for(cfg, "protocol_registration") == [cfg["proxy"]["registration"]]


def test_missing_switch_keeps_existing_routes_and_invalid_setting_is_rejected():
    cfg = config()
    del cfg["email_registration"]["mailbox_proxy_enabled"]
    with runtime_config_scope(cfg):
        assert router.resolve_mailbox_proxy("http://operation.example.test:8080") == cfg["mailbox_proxy"]
    cfg["email_registration"]["mailbox_proxy_enabled"] = "false"
    with pytest.raises(ConfigError, match="mailbox_proxy_enabled must be a boolean"):
        validate_config(cfg)


@pytest.fixture
def local_mail_and_proxy(monkeypatch):
    state = SimpleNamespace(mail_calls=[], proxy_calls=[], payload={"otp": "876543", "time": "2026-12-06T12:00:00Z"})

    class MailHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.mail_calls.append(self.path)
            if "n" in parse_qs(urlsplit(self.path).query):
                self.send_error(400)
                return
            body = json.dumps(state.payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.do_GET()

        def log_message(self, *_):
            pass

    class ProxyHandler(MailHandler):
        def do_GET(self):
            state.proxy_calls.append(self.path)
            self.send_error(502)

    mail = ThreadingHTTPServer(("127.0.0.1", 0), MailHandler)
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    threads = [
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        for server in (mail, proxy)
    ]
    for thread in threads:
        thread.start()
    state.url = f"http://127.0.0.1:{mail.server_port}"
    state.proxy = f"http://127.0.0.1:{proxy.server_port}"
    for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, state.proxy)
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(key, "")
    try:
        yield state
    finally:
        for server in (mail, proxy):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=2)


def test_icloud_snapshot_inbox_and_poll_bypass_all_proxies_when_disabled(local_mail_and_proxy, monkeypatch):
    local = local_mail_and_proxy
    cfg = config(False, local.proxy)
    service = MailboxService.create(cfg)
    mailbox = MailboxAccount(
        email="sample-direct-mode@icloud.com",
        provider="icloud_url",
        token=local.url + "/api/v1/otp?token=synthetic-token",
    )
    monkeypatch.setattr(router, "email_otp_settle_seconds", lambda: 0)
    with runtime_config_scope(cfg):
        saved_payload, local.payload = local.payload, []
        assert router.snapshot_mailbox_message(mailbox, proxy=local.proxy) == ""
        local.payload = saved_payload
        assert len(service.fetch_messages(mailbox, proxy=local.proxy)) == 1
        assert service.poll_otp(mailbox, proxy=local.proxy, timeout=2) == saved_payload["otp"]
    assert len(local.mail_calls) == 3
    assert local.proxy_calls == []


def test_icloud_uses_configured_proxy_when_enabled(local_mail_and_proxy):
    local = local_mail_and_proxy
    service = MailboxService.create(config(True, local.proxy))
    mailbox = MailboxAccount(
        email="sample-proxy-mode@icloud.com",
        provider="icloud_url",
        token=local.url + "/api/v1/otp?token=synthetic-token",
    )
    with pytest.raises(RuntimeError, match="HTTP 502"):
        service.fetch_messages(mailbox)
    assert len(local.proxy_calls) == 1
    assert local.mail_calls == []


@pytest.mark.parametrize(
    "kind", ["smailr", "cfworker", "cfworker-urllib", "remail", "graph-token", "gmail-token", "graph-inbox"]
)
def test_other_mail_http_clients_respect_disabled_switch(kind, local_mail_and_proxy, monkeypatch):
    local = local_mail_and_proxy
    local.payload = {"data": [], "value": [], "access_token": "synthetic-access-token"}
    cfg = config(False, local.proxy)
    cfg["email_registration"]["graph_messages_url"] = local.url + "/graph/messages"
    mailbox = MailboxAccount(
        email="test@example.test",
        token="synthetic-client-id",
        client_secret="synthetic-secret",
        refresh_token="synthetic-refresh",
    )
    with runtime_config_scope(cfg):
        if kind == "smailr":
            assert SmailrClient("synthetic-key", base_url=local.url, proxy=local.proxy).list_mailboxes() == []
        elif kind.startswith("cfworker"):
            if kind == "cfworker-urllib":
                monkeypatch.setattr(cfworker_client.curl_requests, "get", Mock(side_effect=RuntimeError("fallback")))
            result = cfworker_client.CFWorkerMailboxClient(local.url, proxy=local.proxy)._request("GET", "/mailboxes")
            assert result["ok"] is True
        elif kind == "remail":
            monkeypatch.setattr(mailbox_remail, "_remail_base_url", lambda: local.url)
            mailbox_remail._remail_request("GET", "/messages", proxy=local.proxy)
        elif kind == "graph-token":
            assert (
                mailbox_graph.ms_oauth_refresh(mailbox, {"oauth_token_url": local.url + "/token"}, proxy=local.proxy)
                == "synthetic-access-token"
            )
        elif kind == "gmail-token":
            assert (
                mailbox_gmail.refresh_gmail_access_token(
                    mailbox, {"token_url": local.url + "/token"}, proxy=local.proxy
                )
                == "synthetic-access-token"
            )
        else:
            mailbox.access_token = "synthetic-access-token"
            assert router.fetch_mailbox_messages_local(mailbox, proxy=local.proxy) == []
    assert len(local.mail_calls) == 1
    assert local.proxy_calls == []


def test_gmail_imap_ignores_explicit_proxy_when_disabled(monkeypatch):
    direct = Mock()
    proxied = Mock(side_effect=AssertionError("proxy must not be used"))
    monkeypatch.setattr(mailbox_gmail.imaplib, "IMAP4_SSL", direct)
    monkeypatch.setattr(mailbox_gmail, "_ProxiedIMAP4_SSL", proxied)
    with runtime_config_scope(config(False)):
        mailbox_gmail._imap_ssl_client("imap.example.test", proxy="http://proxy.example.test:8080")
    direct.assert_called_once()
    proxied.assert_not_called()
