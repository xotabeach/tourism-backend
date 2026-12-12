"""Store reviewer account: a fixed code for one configured phone, no SMS."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tourism_backend.api.errors import AppError
from tourism_backend.config import Settings
from tourism_backend.modules.identity.application import service
from tourism_backend.modules.identity.application.schemas import OtpRequestIn, OtpVerifyIn
from tourism_backend.modules.identity.infrastructure.models import AuthOtpChallenge, User

PHONE = "+70000000038"
DATABASE_URL = os.environ["DATABASE_URL"]


class _Redis:
    async def incr(self, key: str) -> int:
        return 1

    async def expire(self, key: str, seconds: int) -> None:
        return None


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(DATABASE_URL)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.execute(delete(AuthOtpChallenge).where(AuthOtpChallenge.phone_e164 == PHONE))
        await session.execute(delete(User).where(User.phone_e164 == PHONE))
        await session.commit()
    await engine.dispose()


def _verify(code: str) -> OtpVerifyIn:
    return OtpVerifyIn(phone=PHONE, code=code, privacy_accepted=True, personal_data_accepted=True)


@pytest.mark.asyncio
async def test_review_account_signs_in_with_the_fixed_code_only(session: AsyncSession) -> None:
    settings = Settings(
        review_account_enabled=True, review_account_phone=PHONE, review_account_code="4821"
    )
    redis: Any = _Redis()

    await service.request_otp(
        session, redis, settings, OtpRequestIn(phone=PHONE, display_name="Х"), client_ip="1.1.1.1"
    )
    assert (
        await session.scalar(select(AuthOtpChallenge).where(AuthOtpChallenge.phone_e164 == PHONE))
        is None
    )

    with pytest.raises(AppError):
        await service.verify_otp(session, redis, settings, _verify("1111"), client_ip="1.1.1.1")

    tokens = await service.verify_otp(
        session, redis, settings, _verify("4821"), client_ip="1.1.1.1"
    )
    assert tokens.access_token


@pytest.mark.asyncio
async def test_review_account_is_off_unless_configured(session: AsyncSession) -> None:
    settings = Settings(review_account_phone=PHONE, review_account_code="4821")
    with pytest.raises(AppError):
        await service.verify_otp(
            session,
            _Redis(),
            settings,
            _verify("4821"),
            client_ip="1.1.1.1",  # type: ignore[arg-type]
        )
