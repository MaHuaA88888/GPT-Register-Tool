"""Handler compatibility, safe failures and bounded purchase dispatch (offline)."""

import json
import traceback
from unittest.mock import Mock

import pytest
import requests

from sms_tool.phone import smsbower
from sms_tool.phone import provider_lifecycle
from sms_tool.phone.pool import PhoneSlot


def _response(status, payload):
    response = requests.Response()
    response.status_code = status
    response._content = payload.encode()
    response.encoding = "utf-8"
    response.url = "https://sms.example.test/handler?api_key=synthetic-secret"
    return response


def _client(monkeypatch, *responses):
    request = Mock(side_effect=responses)
    monkeypatch.setattr(smsbower._requests, "get", request)
    client = smsbower.SmsBowerClient(api_key="synthetic-secret", endpoint="https://sms.example.test/handler")
    return client, request


def _actions(request):
    return [call.kwargs["params"]["action"] for call in request.call_args_list]


@pytest.mark.parametrize(
    "status,body",
    [
        (404, "Not Found"),
        (405, "<html>Method not allowed</html>"),
        (200, "BAD_ACTION"),
        (200, '"BAD_ACTION"'),
        (400, '{"title":"BAD_ACTION","details":"synthetic-secret"}'),
    ],
)
def test_unsupported_number_action_falls_back_once_retaining_all_limits(monkeypatch, status, body):
    client, request = _client(monkeypatch, _response(status, body), _response(200, '"ACCESS_NUMBER:act-1:44123456789"'))
    activation = client.get_number("dr", "16", "0.07", "0.05", "12,14")
    assert activation.activation_id == "act-1"
    assert activation.phone == "+44123456789"
    assert activation.country == "16"
    assert _actions(request) == ["getNumberV2", "getNumber"]
    for call in request.call_args_list:
        assert {k: v for k, v in call.kwargs["params"].items() if k != "action"} == {
            "api_key": "synthetic-secret",
            "service": "dr",
            "country": "16",
            "maxPrice": "0.07",
            "minPrice": "0.05",
            "providerIds": "12,14",
        }


def test_v2_success_does_not_request_a_second_number(monkeypatch):
    client, request = _client(
        monkeypatch,
        _response(
            200,
            json.dumps(
                {
                    "activationId": "act-2",
                    "phoneNumber": "44123456789",
                    "activationCost": "0.06",
                }
            ),
        ),
    )
    activation = client.get_number("dr", "16")
    assert activation.price == "0.06"
    assert _actions(request) == ["getNumberV2"]


@pytest.mark.parametrize("status", [200, 400, 404])
@pytest.mark.parametrize("code", ["NO_NUMBERS", "NO_BALANCE", "BAD_KEY", "BAD_SERVICE", "BAD_COUNTRY"])
def test_business_errors_are_not_treated_as_missing_actions(monkeypatch, status, code):
    client, request = _client(
        monkeypatch, _response(status, json.dumps({"title": code, "details": "synthetic-secret"}))
    )
    with pytest.raises(smsbower.SmsHandlerError, match=code) as caught:
        client.get_number()
    assert _actions(request) == ["getNumberV2"]
    assert not caught.value.unsupported
    assert "synthetic-secret" not in str(caught.value)


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
@pytest.mark.parametrize("body", ["BAD_ACTION", "<html>synthetic-secret</html>"])
def test_access_denials_and_server_errors_never_trigger_another_purchase(monkeypatch, status, body):
    client, request = _client(monkeypatch, _response(status, body))
    with pytest.raises(smsbower.SmsHandlerError, match=f"getNumberV2: HTTP {status}"):
        client.get_number()
    assert _actions(request) == ["getNumberV2"]


@pytest.mark.parametrize(
    "error",
    [
        requests.Timeout,
        requests.ConnectionError,
        requests.exceptions.ProxyError,
    ],
)
def test_transport_failure_is_sanitized_and_does_not_trigger_another_purchase(monkeypatch, error):
    client, request = _client(monkeypatch, error("https://sms.example.test/?api_key=synthetic-secret"))
    with pytest.raises(smsbower.SmsHandlerError) as caught:
        client.get_number()
    assert error.__name__ in str(caught.value)
    assert _actions(request) == ["getNumberV2"]
    assert "synthetic-secret" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "body",
    [
        '{"title":"NOT_FOUND","details":"synthetic-secret"}',
        '{"custom_error":"synthetic-secret"}',
        '{"error":{"code":"NO_NUMBERS"},"title":"NOT_FOUND"}',
    ],
)
def test_ambiguous_or_business_json_404_does_not_purchase_via_another_action(monkeypatch, body):
    client, request = _client(monkeypatch, _response(404, body))
    with pytest.raises(smsbower.SmsHandlerError) as caught:
        client.get_number()
    assert _actions(request) == ["getNumberV2"]
    assert "synthetic-secret" not in str(caught.value)


def test_failure_of_both_versions_reports_the_last_action_without_looping(monkeypatch):
    client, request = _client(monkeypatch, _response(404, "Not Found"), _response(404, "<html>synthetic-secret</html>"))
    with pytest.raises(smsbower.SmsHandlerError, match="getNumber: HTTP 404, code=unknown, response=html"):
        client.get_number()
    assert _actions(request) == ["getNumberV2", "getNumber"]


@pytest.mark.parametrize(
    "body",
    [
        "<html>synthetic-secret</html>",
        '{"message":"synthetic-secret"}',
        "[]",
        "{invalid",
        "ACCESS_NUMBER::44123456789",
        "ACCESS_NUMBER:act-1:",
    ],
)
def test_unrecognized_success_response_does_not_leak_or_trigger_another_purchase(monkeypatch, body):
    client, request = _client(monkeypatch, _response(200, body))
    with pytest.raises(smsbower.SmsHandlerError, match="invalid_activation") as caught:
        client.get_number()
    assert _actions(request) == ["getNumberV2"]
    assert "synthetic-secret" not in str(caught.value)


@pytest.mark.parametrize(
    "prices",
    [
        {"16": {"dr": {"cost": "0.06", "count": 3}, "other": {"cost": "0.01", "count": 8}}},
        {"16": {"price": "0.06", "count": 3}},
    ],
)
def test_price_fallback_reads_legacy_offers_without_inventing_provider_ids(monkeypatch, prices):
    client, request = _client(monkeypatch, _response(404, "Not Found"), _response(200, json.dumps(prices)))
    assert client.get_prices("dr", "16") == [
        {"country_id": "16", "service": "dr", "provider_id": "", "price": "0.06", "count": 3}
    ]
    assert _actions(request) == ["getPricesV3", "getPrices"]


def test_v3_provider_prices_still_preserve_provider_identity(monkeypatch):
    client, request = _client(
        monkeypatch, _response(200, '{"16":{"dr":{"18":{"price":"0.06","count":3},"17":{"price":"0.05","count":1}}}}')
    )
    assert [r["provider_id"] for r in client.get_prices("dr", "16")] == ["17", "18"]
    assert _actions(request) == ["getPricesV3"]


def test_json_string_status_and_lifecycle_responses_are_accepted(monkeypatch):
    client, request = _client(
        monkeypatch,
        _response(200, '"STATUS_OK:123456"'),
        _response(200, '"ACCESS_ACTIVATION"'),
        _response(200, '"ACCESS_CANCEL"'),
    )
    assert client.get_status("act-1") == {"status": "OK", "code": "123456"}
    assert client.complete("act-1") is True
    assert client.cancel("act-2") is True
    assert _actions(request) == ["getStatus", "setStatus", "setStatus"]


def test_herosms_slot_reaches_acquisition_through_price_and_number_fallbacks(monkeypatch):
    client, request = _client(
        monkeypatch,
        _response(404, "Not Found"),
        _response(200, '{"16":{"dr":{"cost":"0.06","count":3}}}'),
        _response(200, '"BAD_ACTION"'),
        _response(200, '"ACCESS_NUMBER:act-1:44123456789"'),
    )
    monkeypatch.setattr(provider_lifecycle, "_smsbower_client", lambda slot: client)
    slot = PhoneSlot(phone="", provider="herosms", service="dr", country="16", min_price="0.06", max_price="0.06")
    assert provider_lifecycle._acquire_smsbower_number(slot) is True
    assert slot.activation_id == "act-1"
    assert slot.phone == "+44123456789"
    assert slot.provider_ids == ""
    assert _actions(request) == ["getPricesV3", "getPrices", "getNumberV2", "getNumber"]


@pytest.mark.parametrize(
    "failure",
    [
        requests.Timeout("synthetic-secret"),
        _response(500, '{"title":"NO_NUMBERS"}'),
        _response(403, "NO_NUMBERS"),
        _response(200, "{invalid"),
        _response(404, '{"title":"NOT_FOUND"}'),
    ],
)
def test_uncertain_acquisition_stops_before_trying_another_country(monkeypatch, failure):
    client, request = _client(monkeypatch, _response(200, "{}"), failure)
    monkeypatch.setattr(provider_lifecycle, "_smsbower_client", lambda slot: client)
    slot = PhoneSlot(phone="", provider="herosms", service="dr", country=["16", "38"])
    assert provider_lifecycle._acquire_smsbower_number(slot) is False
    assert _actions(request) == ["getPricesV3", "getNumberV2"]
    assert slot.activation_id == ""


def test_explicit_no_inventory_retains_existing_retry_policy(monkeypatch):
    client, request = _client(
        monkeypatch,
        _response(200, "{}"),
        _response(404, '{"title":"NO_NUMBERS"}'),
        _response(200, "{}"),
        _response(200, "ACCESS_NUMBER:act-1:44123456789"),
    )
    monkeypatch.setattr(provider_lifecycle, "_smsbower_client", lambda slot: client)
    sleep = Mock()
    monkeypatch.setattr(provider_lifecycle.time, "sleep", sleep)
    slot = PhoneSlot(phone="", provider="herosms", service="dr", country="16")
    assert provider_lifecycle._acquire_smsbower_number(slot) is True
    assert _actions(request) == ["getPricesV3", "getNumberV2", "getPricesV3", "getNumberV2"]
    sleep.assert_called_once_with(1)
