"""Opt-in reviewer login stays isolated from normal OTP and privileged users."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from tourism_backend.api.errors import AppError
from tourism_backend.config import Settings
from tourism_backend.modules.identity.application import service
from tourism_backend.modules.identity.application.schemas import (
    OtpRequestIn,
    OtpVerifyIn,
    PhoneChangeRequestIn,
    PhoneChangeVerifyIn,
    TokenPairOut,
)
from tourism_backend.modules.identity.infrastructure.models import User

PHONE = "+70000000038"
CODE = "4821"  # Test fixture only; production uses a separately generated secret.


class Redis:
    def __init__(self):
        self.counts = {}

    async def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key, seconds):
        return None


def settings(**overrides):
    return Settings(
        **{
            "app_env": "test",
            "auth_otp_accept_any": False,
            "review_account_enabled": True,
            "review_account_phone": PHONE,
            "review_account_code": CODE,
            **overrides,
        }
    )


def payload(**overrides):
    return OtpVerifyIn(
        **{
            "phone": PHONE,
            "code": CODE,
            "privacy_accepted": True,
            "personal_data_accepted": True,
            **overrides,
        }
    )


def user(**overrides):
    now = datetime.now(UTC)
    return User(
        **{
            "id": uuid4(),
            "display_name": "Проверяющий RuStore",
            "phone_e164": PHONE,
            "is_internal_account": True,
            "is_expert": False,
            "is_system_account": False,
            "privacy_accepted_at": now,
            "personal_data_accepted_at": now,
            **overrides,
        }
    )


def session(existing=None):
    return SimpleNamespace(
        scalar=AsyncMock(return_value=existing),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
        add=lambda row: None,
        flush=AsyncMock(),
        get=AsyncMock(return_value=existing),
    )


@pytest.mark.parametrize(
    "values",
    [
        {"review_account_enabled": True},
        {"review_account_phone": PHONE},
        {"review_account_code": CODE},
        {"review_account_phone": "+79990001234", "review_account_code": CODE},
        {"review_account_phone": PHONE, "review_account_code": "12345"},
        {"review_account_phone": PHONE, "review_account_code": "１２３４"},
    ],
)
def test_invalid_configuration_is_rejected(values):
    with pytest.raises(ValidationError):
        Settings(**values)


def test_disabled_and_empty_compose_defaults_are_valid_and_secret_is_redacted():
    disabled = Settings(review_account_phone="", review_account_code="")
    assert disabled.review_account_enabled is False
    assert disabled.review_account_phone is disabled.review_account_code is None
    assert CODE not in repr(settings())
    assert CODE not in settings().model_dump_json()


@pytest.mark.parametrize("enabled", [False, True])
async def test_reserved_request_never_creates_challenge_or_sms_but_is_limited(monkeypatch, enabled):
    upsert = AsyncMock(side_effect=AssertionError("Reserved phones must not send SMS"))
    monkeypatch.setattr(service, "_upsert_auth_otp_challenge", upsert)
    s = session()
    redis = Redis()
    for _ in range(service._RATE_REQUEST_LIMIT):
        await service.request_otp(
            s,
            redis,
            settings(review_account_enabled=enabled),
            OtpRequestIn(phone=PHONE, display_name="Проверяющий"),
            client_ip="203.0.113.8",
        )
    with pytest.raises(AppError) as error:
        await service.request_otp(
            s,
            redis,
            settings(review_account_enabled=enabled),
            OtpRequestIn(phone=PHONE, display_name="Проверяющий"),
            client_ip="203.0.113.8",
        )
    assert error.value.code == "rate_limited"
    upsert.assert_not_awaited()
    s.scalar.assert_not_awaited()
    s.execute.assert_not_awaited()


@pytest.mark.parametrize("existing", [False, True])
async def test_correct_review_login_creates_only_internal_ordinary_user(monkeypatch, existing):
    # Renaming the profile is a normal feature, not a way to lose reviewer access.
    previous = user(display_name="Новое имя") if existing else None
    s = session(previous)
    issue = AsyncMock(
        return_value=TokenPairOut(access_token="access", refresh_token="refresh", expires_in=60)
    )
    monkeypatch.setattr(service, "_issue_tokens", issue)
    tokens = await service.verify_otp(s, Redis(), settings(), payload(), client_ip="203.0.113.8")
    assert tokens.access_token == "access"
    account = issue.call_args.kwargs["user"]
    assert account.is_internal_account is True
    assert account.is_system_account is account.is_expert is False
    if existing:
        assert account is previous
    else:
        assert account.display_name == "Проверяющий RuStore"
    assert "pg_advisory_xact_lock" in str(s.execute.call_args.args[0])


@pytest.mark.parametrize(
    ("config", "values"),
    [
        ({"review_account_enabled": False}, {}),
        ({}, {"code": "0000"}),
        ({}, {"phone": "+70000000039"}),
    ],
)
async def test_disabled_wrong_code_or_other_reserved_phone_is_never_an_otp_bypass(config, values):
    s = session()
    with pytest.raises(AppError) as error:
        await service.verify_otp(
            s, Redis(), settings(**config), payload(**values), client_ip="203.0.113.8"
        )
    assert error.value.code == "otp_invalid"
    s.scalar.assert_not_awaited()
    s.execute.assert_not_awaited()


async def test_review_code_cannot_authenticate_a_normal_phone():
    s = session()
    with pytest.raises(AppError) as error:
        await service.verify_otp(
            s, Redis(), settings(), payload(phone="+79001234567"), client_ip="203.0.113.8"
        )
    assert error.value.code == "otp_invalid"
    assert "auth_otp_challenges" in str(s.execute.call_args.args[0])


async def test_review_login_still_requires_both_consents():
    with pytest.raises(AppError) as error:
        await service.verify_otp(
            session(), Redis(), settings(), payload(privacy_accepted=False), client_ip="203.0.113.8"
        )
    assert error.value.code == "consents_required"


@pytest.mark.parametrize(
    "flags", [{"is_internal_account": False}, {"is_expert": True}, {"is_system_account": True}]
)
async def test_fixed_code_never_grants_access_to_conflicting_or_privileged_user(monkeypatch, flags):
    issue = AsyncMock(side_effect=AssertionError("Privileged account must not authenticate"))
    monkeypatch.setattr(service, "_issue_tokens", issue)
    with pytest.raises(AppError) as error:
        await service.verify_otp(
            session(user(**flags)), Redis(), settings(), payload(), client_ip="203.0.113.8"
        )
    assert error.value.code == "otp_invalid"
    issue.assert_not_awaited()


async def test_invalid_attempts_limit_even_the_correct_review_code():
    redis = Redis()
    for _ in range(service._RATE_VERIFY_LIMIT):
        with pytest.raises(AppError):
            await service.verify_otp(
                session(), redis, settings(), payload(code="0000"), client_ip="203.0.113.8"
            )
    with pytest.raises(AppError) as error:
        await service.verify_otp(session(), redis, settings(), payload(), client_ip="203.0.113.8")
    assert error.value.code == "rate_limited"


@pytest.mark.parametrize(
    ("outgoing", "verify"), [(False, False), (False, True), (True, False), (True, True)]
)
async def test_phone_change_cannot_claim_or_move_the_review_number(outgoing, verify):
    account = user(phone_e164=PHONE if outgoing else "+79001234567")
    target = "+79001234567" if outgoing else PHONE
    s = session(account)
    method = service.verify_phone_change if verify else service.request_phone_change
    request = (
        PhoneChangeVerifyIn(
            phone=target, code=CODE, privacy_accepted=True, personal_data_accepted=True
        )
        if verify
        else PhoneChangeRequestIn(phone=target)
    )
    with pytest.raises(AppError) as error:
        await method(s, Redis(), settings(), account.id, request, client_ip="203.0.113.8")
    assert error.value.code == "phone_unavailable"
    s.execute.assert_not_awaited()
