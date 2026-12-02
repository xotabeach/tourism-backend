"""State-machine tests for durable OTP SMS delivery."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest

from tourism_backend.config import Settings
from tourism_backend.modules.identity.application import sms_delivery
from tourism_backend.modules.identity.infrastructure.sms_provider import (
    SmsFailure,
    SmsProviderError,
    SmsSendResult,
    StubSmsProvider,
)
from tourism_backend.modules.runtime_config.application.service import SmsRuntimeSettings


class _Session:
    def __init__(self, job: Any = None, *, scalar_values: list[int] | None = None) -> None:
        self.job = job
        self.commits = 0
        self.executed: list[Any] = []
        self._scalar_values = list(scalar_values or [])

    async def get(self, _model: object, _key: object) -> Any:
        return self.job

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, statement: Any) -> None:
        self.executed.append(statement)

    async def scalar(self, _statement: Any) -> int:
        return self._scalar_values.pop(0)

    async def scalars(self, _statement: Any) -> list[UUID]:
        return [uuid4(), uuid4()]


class _Factory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[_Session]:
        yield self.session


class _Redis:
    def __init__(self) -> None:
        self.count = 0
        self.expiry: int | None = None
        self.locked = False
        self.eval_calls = 0

    async def incr(self, _key: str) -> int:
        self.count += 1
        return self.count

    async def expire(self, _key: str, seconds: int) -> bool:
        self.expiry = seconds
        return True

    async def set(self, _key: str, _value: str, **_kwargs: Any) -> bool:
        if self.locked:
            return False
        self.locked = True
        return True

    async def eval(self, _script: str, _keys: int, _key: str, _token: str) -> int:
        self.eval_calls += 1
        self.locked = False
        return 1


class _Provider:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0
        self.last_text: str | None = None

    async def send(self, *, text: str, **_kwargs: Any) -> SmsSendResult:
        self.calls += 1
        self.last_text = text
        if self.error is not None:
            raise self.error
        return SmsSendResult(provider_sms_id="aero-42")


def _make_job(*, attempts: int = 1) -> Any:
    job = sms_delivery.new_delivery_job(
        Settings(),
        phone_e164="+79001234567",
        code="1234",
        otp_challenge_id=uuid4(),
    )
    job.attempts = attempts
    return job


async def _run_job(monkeypatch: pytest.MonkeyPatch, job: Any, provider: _Provider) -> _Session:
    async def claimed(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def runtime(*_args: Any, **_kwargs: Any) -> SmsRuntimeSettings:
        return SmsRuntimeSettings(
            provider="smsaero", template="Код подтверждения: {code}", sender="КРЫМТРИП"
        )

    async def budget(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sms_delivery, "_claim_job", claimed)
    monkeypatch.setattr(sms_delivery, "effective_sms_settings", runtime)
    monkeypatch.setattr(sms_delivery, "_provider", lambda *_args, **_kwargs: provider)
    monkeypatch.setattr(sms_delivery, "_record_daily_send", budget)
    session = _Session(job)
    await sms_delivery.process_job(  # type: ignore[arg-type]
        _Factory(session), _Redis(), Settings(), job.id
    )
    return session


async def test_success_marks_sent_and_erases_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job()
    provider = _Provider()
    assert job.plaintext_code is None
    assert job.encrypted_code is not None

    session = await _run_job(monkeypatch, job, provider)
    assert provider.calls == 1
    assert provider.last_text == "Код подтверждения: 1234"
    assert job.status == "sent"
    assert job.provider_sms_id == "aero-42"
    assert job.plaintext_code is None
    assert job.encrypted_code is None
    assert session.commits == 1


async def test_definite_failure_is_scheduled_for_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job(attempts=1)
    encrypted_code = job.encrypted_code
    await _run_job(monkeypatch, job, _Provider(SmsProviderError("rejected")))
    assert job.status == "pending"
    assert job.next_attempt_at is not None
    assert job.plaintext_code is None
    assert job.encrypted_code == encrypted_code


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            SmsProviderError("unexpected OTP 1234", category=SmsFailure.REQUEST_REJECTED),
            "request_rejected",
        ),
        (RuntimeError("unexpected OTP 1234"), "internal_failure"),
    ],
)
async def test_retry_persists_and_logs_only_safe_failure_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception, reason: str
) -> None:
    job = _make_job()
    await _run_job(monkeypatch, job, _Provider(error))
    assert job.status == "pending"
    assert job.last_error == reason
    record = next(record for record in caplog.records if record.msg == "sms_delivery_failed")
    assert record.__dict__["reason"] == reason
    assert record.exc_info is None
    assert "1234" not in record.getMessage()


async def test_retry_converts_legacy_row_to_ciphertext(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job()
    job.encrypted_code = None
    job.plaintext_code = "5678"
    await _run_job(monkeypatch, job, _Provider(SmsProviderError("rejected")))
    assert job.status == "pending"
    assert job.plaintext_code is None
    assert job.encrypted_code is not None

    provider = _Provider()
    await _run_job(monkeypatch, job, provider)
    assert provider.last_text == "Код подтверждения: 5678"
    assert job.status == "sent"
    assert job.encrypted_code is None


async def test_ambiguous_failure_is_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job(attempts=1)
    await _run_job(
        monkeypatch,
        job,
        _Provider(SmsProviderError("timeout", ambiguous=True)),
    )
    assert job.status == "failed"
    assert job.next_attempt_at is None
    assert job.plaintext_code is None
    assert job.encrypted_code is None


async def test_last_definite_attempt_is_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job(attempts=3)
    await _run_job(monkeypatch, job, _Provider(SmsProviderError("rejected")))
    assert job.status == "failed"
    assert job.plaintext_code is None
    assert job.encrypted_code is None


async def test_missing_payload_fails_corrupt_job(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job()
    job.encrypted_code = None
    provider = _Provider()
    await _run_job(monkeypatch, job, provider)
    assert job.status == "failed"
    assert provider.calls == 0
    assert job.last_error == "SMS job code is unavailable"


@pytest.mark.parametrize("changed_context", ["job", "challenge", "flow", "phone"])
async def test_changed_context_fails_without_plaintext_fallback(
    monkeypatch: pytest.MonkeyPatch, changed_context: str
) -> None:
    job = _make_job()
    job.plaintext_code = "1234"
    if changed_context == "job":
        job.id = uuid4()
    elif changed_context == "challenge":
        job.otp_challenge_id = uuid4()
    elif changed_context == "flow":
        job.phone_change_challenge_id = job.otp_challenge_id
        job.otp_challenge_id = None
    else:
        job.phone_e164 = "+79009999999"

    provider = _Provider()
    await _run_job(monkeypatch, job, provider)
    assert job.status == "failed"
    assert provider.calls == 0
    assert job.plaintext_code is None
    assert job.encrypted_code is None


async def test_stale_claim_recovery_erases_both_fields() -> None:
    session = _Session()
    await sms_delivery._recover_stale_claims(session)  # type: ignore[arg-type]
    params = session.executed[0].compile().params
    assert params["plaintext_code"] is None
    assert params["encrypted_code"] is None
    assert session.commits == 1


async def test_unclaimed_job_is_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def claimed(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(sms_delivery, "_claim_job", claimed)
    session = _Session(_make_job())
    await sms_delivery.process_job(  # type: ignore[arg-type]
        _Factory(session), _Redis(), Settings(), uuid4()
    )
    assert session.commits == 0


async def test_daily_budget_counter_expires_at_next_midnight() -> None:
    redis = _Redis()
    await sms_delivery._record_daily_send(redis, budget=10)  # type: ignore[arg-type]
    assert redis.count == 1
    assert redis.expiry is not None
    assert 0 < redis.expiry <= 86_400


async def test_sweep_uses_owner_token_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def recover(_session: Any) -> None:
        calls.append("recover")

    async def eligible(_session: Any, *, max_attempts: int) -> list[UUID]:
        assert max_attempts == 3
        calls.append("eligible")
        return []

    async def warn(_session: Any) -> None:
        calls.append("warn")

    monkeypatch.setattr(sms_delivery, "_recover_stale_claims", recover)
    monkeypatch.setattr(sms_delivery, "_eligible_job_ids", eligible)
    monkeypatch.setattr(sms_delivery, "_warn_on_failure_ratio", warn)
    redis = _Redis()
    await sms_delivery.sweep_once(  # type: ignore[arg-type]
        _Factory(_Session()), redis, Settings()
    )
    assert calls == ["recover", "eligible", "warn"]
    assert redis.eval_calls == 1


def test_provider_factory_defaults_to_stub_and_requires_credentials() -> None:
    assert isinstance(sms_delivery._provider(Settings(), "stub"), StubSmsProvider)
    with pytest.raises(SmsProviderError, match="credentials"):
        sms_delivery._provider(Settings(), "smsaero")
    with pytest.raises(SmsProviderError, match="unsupported"):
        sms_delivery._provider(Settings(), "other")
