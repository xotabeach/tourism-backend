"""Contract tests for the SMS Aero v2 OTP transport."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from tourism_backend.modules.identity.infrastructure.sms_provider import (
    SmsAeroProvider,
    SmsFailure,
    SmsProviderError,
    normalize_smsaero_phone,
    reset_sms_provider_state_for_tests,
)


@pytest.fixture(autouse=True)
def _reset_circuit() -> None:
    reset_sms_provider_state_for_tests()


async def test_send_uses_basic_auth_json_and_digit_only_phone() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://gate.smsaero.ru/v2/sms/send"
        expected = base64.b64encode(b"owner@example.com:test-api-key").decode()
        assert request.headers["authorization"] == f"Basic {expected}"
        assert json.loads(await request.aread()) == {
            "number": 79001234567,
            "text": "Код подтверждения: 1234",
            "sign": "КРЫМТРИП",
        }
        return httpx.Response(200, json={"success": True, "data": {"id": 98765}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await SmsAeroProvider(
            email="owner@example.com",
            api_key="test-api-key",
            client=client,
        ).send(
            phone_e164="+79001234567",
            text="Код подтверждения: 1234",
            sender="КРЫМТРИП",
        )

    assert result.provider_sms_id == "98765"


@pytest.mark.parametrize("echo_field", ["message", "result"])
async def test_provider_rejection_excludes_echoed_text(echo_field: str) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, echo_field: "echoed OTP 1234"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SmsAeroProvider(email="a@b.ru", api_key="secret", client=client)
        with pytest.raises(SmsProviderError, match="rejected the request") as error:
            await provider.send(phone_e164="+79001234567", text="Код: 1234", sender="КрымТрип")
    assert error.value.category is SmsFailure.REQUEST_REJECTED
    assert "1234" not in str(error.value)


async def test_missing_message_id_is_failure() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SmsAeroProvider(email="a@b.ru", api_key="secret", client=client)
        with pytest.raises(SmsProviderError, match="message id") as error:
            await provider.send(phone_e164="+79001234567", text="Код: 1234", sender="КрымТрип")
    assert error.value.ambiguous is True


async def test_non_numeric_message_id_cannot_echo_request_data() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": {"id": "echoed OTP 1234"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SmsAeroProvider(email="a@b.ru", api_key="secret", client=client)
        with pytest.raises(SmsProviderError, match="message id") as error:
            await provider.send(phone_e164="+79001234567", text="Код: 1234", sender="КрымТрип")
    assert error.value.category is SmsFailure.INVALID_RESPONSE
    assert error.value.ambiguous is True
    assert "1234" not in str(error.value)


async def test_timeout_is_marked_ambiguous_and_not_safe_to_retry() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("late response for code 1234", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SmsAeroProvider(email="a@b.ru", api_key="secret", client=client)
        with pytest.raises(SmsProviderError) as error:
            await provider.send(phone_e164="+79001234567", text="Код: 1234", sender="КрымТрип")

    assert error.value.ambiguous is True
    assert error.value.category is SmsFailure.TIMEOUT
    assert error.value.__suppress_context__ is True
    assert "1234" not in str(error.value)
    assert "secret" not in str(error.value)


async def test_circuit_opens_after_three_failures() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"success": False, "message": "unavailable"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SmsAeroProvider(email="a@b.ru", api_key="secret", client=client)
        for _ in range(3):
            with pytest.raises(SmsProviderError):
                await provider.send(phone_e164="+79001234567", text="Код: 1234", sender="КрымТрип")
        with pytest.raises(SmsProviderError, match="circuit is open"):
            await provider.send(phone_e164="+79001234567", text="Код: 1234", sender="КрымТрип")
    assert calls == 3


@pytest.mark.parametrize("value", ["", "+abc", "+123456", "+" + "1" * 16])
def test_invalid_phone_is_rejected(value: str) -> None:
    with pytest.raises(SmsProviderError, match="invalid SMS recipient"):
        normalize_smsaero_phone(value)
