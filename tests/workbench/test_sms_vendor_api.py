"""The vendor catalog/balance readers the desktop now asks for over the channel (P7-B).

Both families are covered because the family decides the wire shape, and the
provider table must match `SmsProviderCatalog` on the C# side -- a vendor that
entered one side only is the drift this file prevents.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from sms_tool.providers import sms_vendor_api as api


class _Fake:
    """Records the URLs it was asked for and answers from a script."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def __call__(self, session, url):
        self.urls.append(url)
        return self.responses.pop(0)

    def close(self):
        return None


def _patch_get(monkeypatch, fake):
    monkeypatch.setattr(api, "_get", fake)
    monkeypatch.setattr(api, "_session", lambda: _Fake([]))


def test_family_is_decided_by_the_provider_table_not_the_endpoint():
    assert api.family_of("smsbower") == "sms-activate"
    assert api.family_of("HEROSMS") == "sms-activate"
    assert api.family_of("nexsms") == "nexsms"
    assert api.family_of("unknown-vendor") == ""


def test_sms_activate_balance_reads_the_access_balance_line(monkeypatch):
    _patch_get(monkeypatch, _Fake(["ACCESS_BALANCE:12.34\n"]))

    result = api.read_balance("smsbower", "key", "https://smsbower.page/stubs/handler_api.php")

    assert result == {"ok": True, "balance": "12.34"}


def test_nexsms_balance_reads_the_envelope(monkeypatch):
    _patch_get(monkeypatch, _Fake(['{"code": 0, "data": {"balance": "7.50"}}']))

    result = api.read_balance("nexsms", "key", "https://api.nexsms.net")

    assert result == {"ok": True, "balance": "7.50"}


def test_a_missing_key_is_reported_not_raised():
    assert api.read_balance("smsbower", "", "https://smsbower.page")["ok"] is False
    assert api.read_catalog("nexsms", "key", "")["ok"] is False


def test_sms_activate_catalog_joins_the_price_list_and_drops_unrentable_countries(monkeypatch):
    countries = '{"38": {"eng": "Indonesia", "chn": "印度尼西亚"}, "999": {"eng": "Nowhere"}}'
    prices = '{"38": {"cost": "0.25", "count": 42}}'
    _patch_get(monkeypatch, _Fake([countries, prices]))

    result = api.read_catalog("smsbower", "key", "https://smsbower.page", "dr")

    assert result["ok"] is True
    assert [country["id"] for country in result["countries"]] == ["38"]
    assert result["countries"][0]["tiers"] == [{"price": "0.25", "count": 42}]


def test_sms_activate_catalog_falls_back_to_get_prices(monkeypatch):
    countries = '{"38": {"eng": "Indonesia"}}'
    empty_v3 = "{}"
    prices = '{"38": {"cost": "0.30", "count": 5}}'
    _patch_get(monkeypatch, _Fake([countries, empty_v3, prices]))

    result = api.read_catalog("smsbower", "key", "https://smsbower.page", "dr")

    assert result["countries"][0]["tiers"] == [{"price": "0.30", "count": 5}]


def test_nexsms_catalog_merges_names_and_price_map(monkeypatch):
    countries = '{"data": [{"id": "38", "name": "Indonesia"}]}'
    service = '{"data": [{"countryId": "38", "priceMap": {"0.40": 9}}]}'
    _patch_get(monkeypatch, _Fake([countries, service]))

    result = api.read_catalog("nexsms", "key", "https://api.nexsms.net", "dr")

    assert result["countries"] == [
        {"id": "38", "name": "Indonesia", "name_zh": "", "tiers": [{"price": "0.40", "count": 9}]}
    ]


def test_a_transport_failure_becomes_a_reported_error(monkeypatch):
    def boom(session, url):
        raise OSError("connection refused")

    monkeypatch.setattr(api, "_get", boom)
    monkeypatch.setattr(api, "_session", lambda: _Fake([]))

    result = api.read_catalog("smsbower", "key", "https://smsbower.page")

    assert result["ok"] is False
    assert "transport:" in result["error"]


@pytest.mark.parametrize("provider", ["herosms", "grizzly", "smsbower"])
def test_nested_service_costs_load_all_countries_and_never_mix_services(monkeypatch, provider):
    countries = {"38": {"eng": "Ghana", "chn": "加纳"}, "6": {"eng": "Indonesia"}, "2": {"eng": "Kazakhstan"}}
    prices = {
        "38": {"dr": {"cost": 0.054, "count": 42}, "other": {"cost": 9, "count": 1}},
        "6": {"dr": {"price": "0.09", "count": 3}},
        "2": {"other": {"cost": 1, "count": 100}},
    }
    fake = _Fake([json.dumps(countries), "BAD_ACTION", json.dumps(prices)])
    _patch_get(monkeypatch, fake)
    result = api.read_catalog(provider, "synthetic-key", "https://sms.example.test/handler", "dr")
    assert result["ok"] is True
    assert [(row["id"], row["tiers"]) for row in result["countries"]] == [
        ("38", [{"price": "0.054", "count": 42}]),
        ("6", [{"price": "0.09", "count": 3}]),
    ]
    assert [parse_qs(urlparse(url).query)["action"][0] for url in fake.urls] == [
        "getCountries",
        "getPricesV3",
        "getPrices",
    ]


def test_v3_provider_offers_keep_price_inventory_and_provider_identity(monkeypatch):
    countries = '[{"id": 0, "eng": "Russia"}, {"id": 38, "eng": "Ghana"}]'
    prices = '{"0":{"dr":{"cost": "0.5", "count": 0}},"38":{"dr":{"17":{"price":"0.09","count":5},"28":{"price":"0.05","count":10}}}}'
    fake = _Fake([countries, prices])
    _patch_get(monkeypatch, fake)
    result = api.read_catalog("smsbower", "synthetic", "https://sms.example.test/handler")
    assert result["countries"][0]["id"] == "0"
    assert result["countries"][0]["tiers"][0]["count"] == 0
    assert result["countries"][1]["tiers"] == [
        {"price": "0.05", "count": 10, "provider_ids": "28"},
        {"price": "0.09", "count": 5, "provider_ids": "17"},
    ]
    assert len(fake.urls) == 2  # V3 succeeded: no redundant legacy request.


@pytest.mark.parametrize("status", [404, 405])
def test_missing_v3_http_action_falls_back_without_hiding_other_errors(monkeypatch, status):
    actions = []

    def request(session, method, url, **kwargs):
        action = parse_qs(urlparse(url).query)["action"][0]
        actions.append(action)
        payload = {
            "getCountries": '{"38":{"id":38,"eng":"Ghana"}}',
            "getPricesV3": "not found",
            "getPrices": '{"38":{"dr":{"cost":"0.054","count":7}}}',
        }[action]
        return SimpleNamespace(status_code=status if action == "getPricesV3" else 200, text=payload)

    monkeypatch.setattr(api.ports, "request", request)
    monkeypatch.setattr(api, "_session", lambda: _Fake([]))
    result = api.read_catalog("herosms", "synthetic", "https://sms.example.test/handler")
    assert result["countries"][0]["tiers"] == [{"price": "0.054", "count": 7}]
    assert actions == ["getCountries", "getPricesV3", "getPrices"]


@pytest.mark.parametrize(
    "body,error", [("BAD_KEY", "BAD_KEY"), ('"NO_KEY"', "NO_KEY"), ("<html>private-content</html>", "balance_missing")]
)
def test_balance_retains_safe_vendor_failure_reason(monkeypatch, body, error):
    _patch_get(monkeypatch, _Fake([body]))
    assert api.read_balance("herosms", "synthetic", "https://sms.example.test/handler") == {"ok": False, "error": error}


def test_balance_accepts_documented_json_string_and_zero(monkeypatch):
    _patch_get(monkeypatch, _Fake(['"ACCESS_BALANCE:0"']))
    assert api.read_balance("herosms", "synthetic", "https://sms.example.test/handler") == {"ok": True, "balance": "0"}


def test_both_price_failures_are_named_without_raw_response(monkeypatch):
    _patch_get(monkeypatch, _Fake(['{"38":{"eng":"Ghana"}}', "<html>private-key</html>", '"BAD_ACTION"']))
    result = api.read_catalog("herosms", "private-key", "https://sms.example.test/handler")
    assert result == {"ok": False, "error": "getPricesV3:invalid_response;getPrices:BAD_ACTION"}


def test_credential_failure_is_not_reported_as_an_empty_catalog(monkeypatch):
    fake = _Fake(['{"38":{"eng":"Ghana"}}', '"BAD_KEY"'])
    _patch_get(monkeypatch, fake)
    assert api.read_catalog("herosms", "synthetic", "https://sms.example.test/handler") == {
        "ok": False,
        "error": "getPricesV3:BAD_KEY",
    }
    assert len(fake.urls) == 2


def test_transport_exception_cannot_echo_the_key_to_the_desktop(monkeypatch):
    def fail(session, url):
        raise OSError(url)

    monkeypatch.setattr(api, "_get", fail)
    monkeypatch.setattr(api, "_session", lambda: _Fake([]))
    for read in [api.read_catalog, api.read_balance]:
        result = read("herosms", "private-key", "https://sms.example.test/handler")
        assert result == {"ok": False, "error": "transport:OSError"}


@pytest.mark.parametrize("status", [401, 403, 429])
def test_rejected_read_is_explicit_and_never_retried_as_legacy(monkeypatch, status):
    actions = []

    def request(session, method, url, **kwargs):
        actions.append(parse_qs(urlparse(url).query)["action"][0])
        return SimpleNamespace(status_code=status, text="private-response")

    monkeypatch.setattr(api.ports, "request", request)
    monkeypatch.setattr(api, "_session", lambda: _Fake([]))
    assert api.read_catalog("herosms", "private-key", "https://sms.example.test/handler") == {
        "ok": False,
        "error": f"http_{status}",
    }
    assert actions == ["getCountries"]
