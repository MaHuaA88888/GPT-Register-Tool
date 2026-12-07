"""SMSBower handler API client.

The API is compatible with the common sms-activate handler protocol:
acquire a number, poll its activation status, then complete/cancel it.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Optional

import requests as _requests

from .sms_providers import PROVIDERS as _PROVIDERS
from ..kernel.native_loader import load_native_module


_LOGGER = logging.getLogger(__name__)

_NATIVE_SMSBOWER_PHONE = load_native_module(
    "sms-messaging-rs", "sms_messaging_rs.smsbower_phone", "RUST_ANYTHING_UNIT_SMSBOWER_PHONE"
)
_NATIVE_NORMALIZE_PHONE = getattr(_NATIVE_SMSBOWER_PHONE, "normalize_phone", None)

# The host lives in the provider registry so every vendor speaking this protocol
# shares one declaration. This client is protocol-level; which host it points at
# is decided per instance via ``endpoint``.
DEFAULT_ENDPOINT = _PROVIDERS["smsbower"].default_endpoint
OPENAI_SERVICE_CODE = "dr"
GHANA_COUNTRY_CODE = "38"

SERVICE_ALIASES = {
    "openai": OPENAI_SERVICE_CODE,
    "chatgpt": OPENAI_SERVICE_CODE,
    "openai(chatgpt)": OPENAI_SERVICE_CODE,
    "openai (chatgpt)": OPENAI_SERVICE_CODE,
}

COUNTRY_ALIASES = {
    "ghana": GHANA_COUNTRY_CODE,
    "gh": GHANA_COUNTRY_CODE,
    "+233": GHANA_COUNTRY_CODE,
    "233": GHANA_COUNTRY_CODE,
}


def normalize_service(service: str) -> str:
    value = str(service or OPENAI_SERVICE_CODE).strip()
    if not value:
        return OPENAI_SERVICE_CODE
    return SERVICE_ALIASES.get(value.lower(), value)


def normalize_country(country: str) -> str:
    value = str(country or GHANA_COUNTRY_CODE).strip()
    if not value:
        return GHANA_COUNTRY_CODE
    return COUNTRY_ALIASES.get(value.lower(), value)


def normalize_phone(phone: str) -> str:
    if _NATIVE_NORMALIZE_PHONE is not None and isinstance(phone, str):
        return _NATIVE_NORMALIZE_PHONE(phone)
    value = str(phone or "").strip()
    if not value:
        return ""
    if value.startswith("+"):
        return "+" + "".join(ch for ch in value[1:] if ch.isdigit())
    if value.startswith("00"):
        return "+" + "".join(ch for ch in value[2:] if ch.isdigit())
    digits = "".join(ch for ch in value if ch.isdigit())
    return f"+{digits}" if digits else ""


def _as_price(value) -> float:
    try:
        return float(str(value or "").strip())
    except Exception:
        return 0.0


_HANDLER_ERROR_CODES = frozenset(
    {
        "BAD_ACTION",
        "BAD_KEY",
        "NO_KEY",
        "NO_KEY_FOUND",
        "BAD_SERVICE",
        "BAD_COUNTRY",
        "NO_BALANCE",
        "NO_NUMBERS",
        "BANNED",
        "BAD_STATUS",
        "WRONG_MAX_PRICE",
        "NO_ACTIVATION",
        "NOT_FOUND",
        "UNPROCESSABLE_ENTITY",
        "ERROR_SQL",
    }
)


def _handler_error_code(payload) -> str:
    """Only fixed error tokens may leave the client; bodies can echo credentials."""
    if isinstance(payload, str):
        token = payload.strip().split(":", 1)[0]
        return token if token in _HANDLER_ERROR_CODES else ""
    if isinstance(payload, dict):
        for key in ("error", "code", "message", "details", "title"):
            code = _handler_error_code(payload.get(key))
            if code:
                return code
    return ""


class SmsHandlerError(RuntimeError):
    """Safe operation/status diagnostics, without a request URL or response body."""

    def __init__(self, action: str, *, status: int = 0, code: str = "", kind: str = "", unsupported=False):
        self.unsupported = unsupported
        self.retryable_no_numbers = code == "NO_NUMBERS" and status in {200, 400, 404}
        super().__init__(f"{action}: HTTP {status}, code={code or 'unknown'}, response={kind}")


def _handler_response(response, action: str) -> str:
    body = response.text.strip()
    try:
        payload = json.loads(body)
    except ValueError:
        payload = body
    code = _handler_error_code(payload)
    status = response.status_code
    kind = "json" if isinstance(payload, (dict, list)) else "html" if body.startswith("<") else "text"
    if code or not 200 <= status < 300:
        # A structured 404 may be a business failure (e.g. no inventory), not a
        # missing action. Never treat an unknown JSON error as permission to buy again.
        unsupported = (code == "BAD_ACTION" and status in {200, 400, 404, 405}) or (
            status in {404, 405} and not code and kind != "json"
        )
        raise SmsHandlerError(action, status=status, code=code, kind=kind, unsupported=unsupported)
    return payload.strip() if isinstance(payload, str) else body


@dataclass
class SmsBowerActivation:
    activation_id: str
    phone: str
    service: str
    country: str
    price: str = ""
    acquired_at: float = field(default_factory=time.time)


@dataclass
class SmsBowerClient:
    api_key: str = ""
    endpoint: str = DEFAULT_ENDPOINT
    timeout: int = 15

    def _do(self, action: str, params: dict | None = None) -> str:
        query = {"api_key": self.api_key, "action": action}
        if params:
            query.update(params)
        try:
            response = _requests.get(self.endpoint, params=query, timeout=self.timeout)
        except _requests.RequestException as exc:
            # Transport messages commonly include the full URL, including api_key.
            raise SmsHandlerError(action, kind=f"transport:{type(exc).__name__}") from None
        return _handler_response(response, action)

    def _do_compatible(self, action: str, fallback: str, params: dict) -> str:
        try:
            return self._do(action, params)
        except SmsHandlerError as exc:
            if not exc.unsupported:
                raise
            _LOGGER.info("SMS handler %s unavailable; using %s (%s)", action, fallback, exc)
        # Exactly one fallback, with every price/provider restriction retained.
        # Timeouts, 5xx, auth errors and ambiguous responses never reach here.
        return self._do(fallback, params)

    def get_number(
        self,
        service: str = OPENAI_SERVICE_CODE,
        country: str = GHANA_COUNTRY_CODE,
        max_price: str = "",
        min_price: str = "",
        provider_ids: str = "",
    ) -> SmsBowerActivation:
        service_code = normalize_service(service)
        country_code = normalize_country(country)
        params = {"service": service_code, "country": country_code}
        if max_price:
            params["maxPrice"] = str(max_price)
        if min_price:
            params["minPrice"] = str(min_price)
        if provider_ids:
            params["providerIds"] = str(provider_ids)

        result = self._do_compatible("getNumberV2", "getNumber", params)
        if result.startswith("{"):
            return self._parse_get_number_v2(result, service_code, country_code)
        return self._parse_access_number(result, service_code, country_code)

    def _parse_get_number_v2(self, result: str, service: str, country: str) -> SmsBowerActivation:
        try:
            data = json.loads(result)
        except ValueError:
            raise SmsHandlerError("getNumber", code="invalid_activation", kind="json") from None
        activation_id = str(data.get("activationId") or data.get("activation_id") or data.get("id") or "").strip()
        phone = normalize_phone(data.get("phoneNumber") or data.get("phone") or data.get("number") or "")
        price = str(data.get("activationCost") or data.get("price") or "")
        if not activation_id or not phone:
            raise SmsHandlerError("getNumber", code=_handler_error_code(data) or "invalid_activation", kind="json")
        return SmsBowerActivation(
            activation_id=activation_id,
            phone=phone,
            service=service,
            country=country,
            price=price,
        )

    def _parse_access_number(self, result: str, service: str, country: str) -> SmsBowerActivation:
        parts = result.split(":", 2)
        if len(parts) != 3 or parts[0] != "ACCESS_NUMBER":
            raise SmsHandlerError("getNumber", code=_handler_error_code(result) or "invalid_activation", kind="text")
        activation_id = parts[1].strip()
        phone = normalize_phone(parts[2])
        if not activation_id or not phone:
            raise SmsHandlerError("getNumber", code="invalid_activation", kind="text")
        return SmsBowerActivation(
            activation_id=activation_id,
            phone=phone,
            service=service,
            country=country,
        )

    def get_status(self, activation_id: str) -> dict:
        result = self._do("getStatus", {"id": activation_id})
        return self._parse_status(result)

    def _parse_status(self, result: str) -> dict:
        if result.startswith("STATUS_OK:"):
            code = result[len("STATUS_OK:") :].strip().strip("'\"")
            return {"status": "OK", "code": code}
        if result == "STATUS_WAIT_CODE":
            return {"status": "WAIT_CODE"}
        if result.startswith("STATUS_WAIT_RETRY:"):
            code = result[len("STATUS_WAIT_RETRY:") :].strip().strip("'\"")
            return {"status": "WAIT_RETRY", "code": code}
        if result == "STATUS_CANCEL":
            return {"status": "CANCEL"}
        raise SmsHandlerError("getStatus", code=_handler_error_code(result) or "invalid_status", kind="text")

    def wait_for_code(
        self,
        activation_id: str,
        timeout: int = 120,
        poll_interval: int = 5,
        previous_code: str = "",
        accept_wait_retry: bool = False,
    ) -> Optional[str]:
        deadline = time.time() + timeout
        attempt = 0
        previous_code = str(previous_code or "").strip()
        while time.time() < deadline:
            attempt += 1
            try:
                status = self.get_status(activation_id)
                if status["status"] == "OK":
                    code = str(status.get("code") or "").strip()
                    if code and code != previous_code:
                        return code
                if status["status"] == "WAIT_RETRY":
                    code = str(status.get("code") or "").strip()
                    if accept_wait_retry and code and code != previous_code:
                        return code
                if status["status"] == "CANCEL":
                    print(f"  [smsbower] activation {activation_id} was cancelled")
                    return None
            except Exception as exc:
                print(f"  [smsbower] poll attempt {attempt} error: {exc}")
            wait = min(poll_interval, max(1, deadline - time.time()))
            if wait > 0:
                time.sleep(wait)
        return None

    def set_status(self, activation_id: str, status: str) -> str:
        return self._do("setStatus", {"id": activation_id, "status": str(status)})

    def complete(self, activation_id: str) -> bool:
        try:
            return self.set_status(activation_id, "6") == "ACCESS_ACTIVATION"
        except Exception:
            return False

    def cancel(self, activation_id: str) -> bool:
        """Release an activation; True only on the vendor's ``ACCESS_CANCEL``.

        🔴 The vendor's actual answer is now logged when it is *not*
        ``ACCESS_CANCEL``.  Until 2026-09-22 that answer was destroyed twice over:
        the exception was swallowed into ``False``, and
        ``phone_reuse._cancel_smsbower_activation`` then **ignored the return
        value entirely**.  This handler family (sms-activate protocol) refuses to
        cancel an activation younger than a minimum lifetime, answering something
        like ``EARLY_CANCEL_DENIED`` -- so "refused because too early" and "the
        network died" were indistinguishable in every log.

        That is what made the deferred-cancel question (does this vendor have an
        early-cancel window at all?) unanswerable: answering it would have needed
        a paid dedicated probe.  Logging the reply costs nothing, changes no
        behaviour, and lets the next real run answer it for free.
        """
        try:
            status = self.set_status(activation_id, "8")
        except Exception as error:
            _LOGGER.warning(
                "smsbower cancel errored for activation %s: %s",
                activation_id,
                error,
                extra={"event": "smsbower_cancel_failed", "activation_id": activation_id},
            )
            return False
        if status == "ACCESS_CANCEL":
            return True
        _LOGGER.warning(
            "smsbower refused to cancel activation %s: %s",
            activation_id,
            status,
            extra={
                "event": "smsbower_cancel_refused",
                "activation_id": activation_id,
                "vendor_status": status,
            },
        )
        return False

    def request_additional(self, activation_id: str) -> bool:
        try:
            return self.set_status(activation_id, "3") in {"ACCESS_RETRY_GET", "ACCESS_READY"}
        except Exception:
            return False

    def get_countries(self) -> list[dict]:
        result = self._do("getCountries")
        data = json.loads(result)
        countries = []
        items = data.values() if isinstance(data, dict) else data
        for key, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            country_id = str(item.get("activate_org_code") or item.get("id") or item.get("country_id") or key)
            name = item.get("eng") or item.get("title") or item.get("name") or str(key)
            countries.append({"id": country_id, "name": name, "prefix": item.get("prefix", "")})
        return countries

    def get_prices(self, service: str = "", country: str = "") -> list[dict]:
        params = {}
        if service:
            params["service"] = normalize_service(service)
        if country:
            params["country"] = normalize_country(country)
        result = self._do_compatible("getPricesV3", "getPrices", params)
        data = json.loads(result)
        return _flatten_prices(data, service=params.get("service", ""))


def _flatten_prices(data, service: str = "") -> list[dict]:
    offers = []
    if not isinstance(data, dict):
        return offers
    for country_id, by_service in data.items():
        if not isinstance(by_service, dict):
            continue
        if service and ("cost" in by_service or "price" in by_service):
            by_service = {service: by_service}
        for service_code, by_provider in by_service.items():
            if not isinstance(by_provider, dict):
                continue
            if service and service_code != service:
                continue
            if "cost" in by_provider or "price" in by_provider:
                by_provider = {"": by_provider}
            for provider_id, offer in by_provider.items():
                if not isinstance(offer, dict):
                    continue
                offers.append(
                    {
                        "country_id": str(country_id),
                        "service": str(service_code),
                        "provider_id": str(offer.get("provider_id") or provider_id),
                        "price": str(offer.get("cost", offer.get("price", ""))),
                        "count": offer.get("count", 0),
                    }
                )
    return sorted(offers, key=lambda item: (_as_price(item.get("price")), str(item.get("provider_id"))))
