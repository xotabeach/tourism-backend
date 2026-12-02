"""Profile / support security regressions."""

from __future__ import annotations

import io
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from tourism_backend.config import Settings
from tourism_backend.db.redis import create_redis_client
from tourism_backend.main import create_app

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://tourism:local-tourism-password@localhost:5433/tourism",
)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6380/0")


async def _deps_available() -> bool:
    try:
        engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        await engine.dispose()
        redis = create_redis_client(Settings(redis_url=REDIS_URL))
        await redis.ping()
        await redis.aclose()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture
async def live_client() -> AsyncIterator[AsyncClient]:
    if not await _deps_available():
        if os.getenv("CI") or os.getenv("REQUIRE_INTEGRATION_DEPS") == "1":
            pytest.fail("Postgres/Redis required for integration tests are unavailable")
        pytest.skip("Postgres/Redis for integration tests are unavailable")

    settings = Settings(
        app_env="test",
        database_url=DATABASE_URL,
        database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
        redis_url=REDIS_URL,
        auth_otp_accept_any=True,
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
    )
    app = create_app(settings)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await app.state.redis.aclose()
    await app.state.engine.dispose()


async def _login(client: AsyncClient, phone: str, name: str = "Тестер") -> dict:
    req = await client.post(
        "/api/v1/auth/otp/request",
        json={"display_name": name, "phone": phone},
    )
    assert req.status_code == 204, req.text
    verify = await client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    assert verify.status_code == 200, verify.text
    return verify.json()


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_patch_name_and_media(live_client: AsyncClient) -> None:
    phone = f"+7902{uuid4().int % 10_000_000:07d}"
    tokens = await _login(live_client, phone=phone, name="Старое")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    patched = await live_client.patch(
        "/api/v1/me",
        headers=headers,
        json={"display_name": "Новое Имя"},
    )
    assert patched.status_code == 200
    assert patched.json()["display_name"] == "Новое Имя"

    upload = await live_client.post(
        "/api/v1/me/avatar",
        headers=headers,
        files={"file": ("a.png", _png_bytes(), "image/png")},
    )
    assert upload.status_code == 200, upload.text
    avatar_url = upload.json()["avatar_url"]
    assert avatar_url.startswith("/media/profiles/")
    assert avatar_url.endswith(".webp")

    bad = await live_client.post(
        "/api/v1/me/cover",
        headers=headers,
        files={"file": ("x.bin", b"not-an-image" + b"0" * 100, "application/octet-stream")},
    )
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_phone_change_flow(live_client: AsyncClient) -> None:
    phone = f"+7903{uuid4().int % 10_000_000:07d}"
    new_phone = f"+7904{uuid4().int % 10_000_000:07d}"
    tokens = await _login(live_client, phone=phone)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    req = await live_client.post(
        "/api/v1/me/phone/otp/request",
        headers=headers,
        json={"phone": new_phone},
    )
    assert req.status_code == 204, req.text

    verify = await live_client.post(
        "/api/v1/me/phone/otp/verify",
        headers=headers,
        json={
            "phone": new_phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    assert verify.status_code == 200, verify.text
    assert verify.json()["phone"] == new_phone


@pytest.mark.asyncio
async def test_support_ticket_ownership(live_client: AsyncClient) -> None:
    phone_a = f"+7905{uuid4().int % 10_000_000:07d}"
    phone_b = f"+7906{uuid4().int % 10_000_000:07d}"
    tokens_a = await _login(live_client, phone=phone_a, name="A")
    tokens_b = await _login(live_client, phone=phone_b, name="B")
    headers_a = {"Authorization": f"Bearer {tokens_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tokens_b['access_token']}"}

    created = await live_client.post(
        "/api/v1/support/tickets",
        headers=headers_a,
        json={
            "kind": "chat",
            "subject": "Помощь",
            "body": "Здравствуйте, нужна помощь с маршрутом",
        },
    )
    assert created.status_code == 200, created.text
    ticket = created.json()
    assert len(ticket["messages"]) >= 2
    ticket_id = ticket["id"]

    foreign = await live_client.get(
        f"/api/v1/support/tickets/{ticket_id}",
        headers=headers_b,
    )
    assert foreign.status_code == 404

    oversized = await live_client.post(
        "/api/v1/support/tickets",
        headers=headers_a,
        json={
            "kind": "app_error",
            "subject": "x",
            "body": "x" * 5000,
        },
    )
    assert oversized.status_code == 422

    sqli = await live_client.post(
        f"/api/v1/support/tickets/{ticket_id}/messages",
        headers=headers_a,
        json={"body": "'; DROP TABLE support_tickets;--"},
    )
    assert sqli.status_code == 200
    assert sqli.json()["body"].startswith("';")

    unauth = await live_client.get("/api/v1/support/tickets")
    assert unauth.status_code == 401


@pytest.mark.asyncio
async def test_support_ticket_attachments(live_client: AsyncClient) -> None:
    phone_a = f"+7907{uuid4().int % 10_000_000:07d}"
    phone_b = f"+7908{uuid4().int % 10_000_000:07d}"
    tokens_a = await _login(live_client, phone=phone_a, name="A")
    tokens_b = await _login(live_client, phone=phone_b, name="B")
    headers_a = {"Authorization": f"Bearer {tokens_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {tokens_b['access_token']}"}

    created = await live_client.post(
        "/api/v1/support/tickets",
        headers=headers_a,
        json={
            "kind": "app_error",
            "subject": "Вылетает",
            "body": "Приложение вылетает на главном экране",
        },
    )
    assert created.status_code == 200, created.text
    ticket_id = created.json()["id"]

    foreign = await live_client.post(
        f"/api/v1/support/tickets/{ticket_id}/attachments",
        headers=headers_b,
        files={"file": ("a.png", _png_bytes(), "image/png")},
    )
    assert foreign.status_code == 404

    bad = await live_client.post(
        f"/api/v1/support/tickets/{ticket_id}/attachments",
        headers=headers_a,
        files={"file": ("x.bin", b"not-an-image" + b"0" * 100, "application/octet-stream")},
    )
    assert bad.status_code == 400

    uploaded = await live_client.post(
        f"/api/v1/support/tickets/{ticket_id}/attachments",
        headers=headers_a,
        files={"file": ("a.png", _png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    attachment = uploaded.json()
    assert attachment["url"].startswith(f"/api/v1/support/tickets/{ticket_id}/attachments/")
    assert attachment["url"].endswith("/content")

    anonymous_image = await live_client.get(attachment["url"])
    assert anonymous_image.status_code == 401
    foreign_image = await live_client.get(attachment["url"], headers=headers_b)
    assert foreign_image.status_code == 404
    owner_image = await live_client.get(attachment["url"], headers=headers_a)
    assert owner_image.status_code == 200
    assert owner_image.headers["content-type"] == "image/webp"
    assert owner_image.headers["cache-control"] == "private, no-store"
    assert owner_image.content

    from tourism_backend.modules.support.application.attachments import _MEDIA_ROOT

    saved_file = next((_MEDIA_ROOT / "support" / ticket_id).glob("*.webp"))
    legacy_url = "/media/" + saved_file.relative_to(_MEDIA_ROOT).as_posix()
    legacy_image = await live_client.get(legacy_url)
    assert legacy_image.status_code == 404
    assert (await live_client.get(legacy_url, headers=headers_a)).status_code == 404
    for variant in (
        legacy_url.replace("/support/", "/%73upport/"),
        legacy_url.replace("/media/support/", "/media//support/"),
    ):
        assert (await live_client.get(variant)).status_code == 404
    admin_image = await live_client.get(
        f"/admin/support-ticket/attachments/{ticket_id}/{attachment['id']}"
    )
    assert admin_image.status_code == 302

    fetched = await live_client.get(
        f"/api/v1/support/tickets/{ticket_id}",
        headers=headers_a,
    )
    assert fetched.status_code == 200, fetched.text
    assert [item["id"] for item in fetched.json()["attachments"]] == [attachment["id"]]

    for _ in range(2):
        extra = await live_client.post(
            f"/api/v1/support/tickets/{ticket_id}/attachments",
            headers=headers_a,
            files={"file": ("a.png", _png_bytes(), "image/png")},
        )
        assert extra.status_code == 200, extra.text

    over_limit = await live_client.post(
        f"/api/v1/support/tickets/{ticket_id}/attachments",
        headers=headers_a,
        files={"file": ("a.png", _png_bytes(), "image/png")},
    )
    assert over_limit.status_code == 409


@pytest.mark.asyncio
async def test_patch_preferences(live_client: AsyncClient) -> None:
    phone = f"+7909{uuid4().int % 10_000_000:07d}"
    tokens = await _login(live_client, phone=phone)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    before = await live_client.get("/api/v1/me", headers=headers)
    assert before.status_code == 200, before.text
    assert before.json()["preferred_categories"] == []
    assert before.json()["preferences_updated_at"] is None

    patched = await live_client.patch(
        "/api/v1/me/preferences",
        headers=headers,
        json={
            "preferred_categories": ["Природа", "Смотровые"],
            "preferred_difficulty": "moderate",
            "preferred_duration": "d3_5",
            "travels_with_kids": True,
            "travels_with_pets": False,
        },
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["preferred_categories"] == ["Природа", "Смотровые"]
    assert body["preferred_difficulty"] == "moderate"
    assert body["preferred_duration"] == "d3_5"
    assert body["preferred_transport"] is None
    assert body["travels_with_kids"] is True
    assert body["travels_with_pets"] is False
    assert body["preferences_updated_at"] is not None

    invalid = await live_client.patch(
        "/api/v1/me/preferences",
        headers=headers,
        json={"preferred_categories": ["Не категория"]},
    )
    assert invalid.status_code == 422

    # The first quiz's words are no longer accepted.
    legacy = await live_client.patch(
        "/api/v1/me/preferences",
        headers=headers,
        json={"preferred_categories": ["Море"]},
    )
    assert legacy.status_code == 422

    # «На транспорте» replaces a difficulty, it does not go with one.
    on_transport = await live_client.patch(
        "/api/v1/me/preferences",
        headers=headers,
        json={"preferred_transport": "car"},
    )
    assert on_transport.status_code == 200, on_transport.text
    assert on_transport.json()["preferred_transport"] == "car"
    assert on_transport.json()["preferred_difficulty"] is None
    both = await live_client.patch(
        "/api/v1/me/preferences",
        headers=headers,
        json={"preferred_transport": "car", "preferred_difficulty": "easy"},
    )
    assert both.status_code == 422

    unauth = await live_client.patch(
        "/api/v1/me/preferences",
        json={"preferred_categories": []},
    )
    assert unauth.status_code == 401


@pytest.mark.asyncio
async def test_support_alert_retries_without_sending_ticket_content(monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from tourism_backend.modules.support.application import alerts
    from tourism_backend.modules.support.infrastructure.models import SupportAlert

    if not await _deps_available():
        pytest.fail("PostgreSQL and Redis are required for the support alert test")
    settings = Settings(
        app_env="test",
        database_url=DATABASE_URL,
        database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
        redis_url=REDIS_URL,
        auth_otp_accept_any=True,
        support_alert_batch_seconds=0,
        support_alert_channel="both",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_bot_token="123:fixture",
        support_alert_chat_id="-100123",
        support_alert_smtp_host="smtp.example.test",
        support_alert_smtp_user="ops",
        support_alert_smtp_password="fixture",
        support_alert_email_from="ops@example.test",
        support_alert_email_to="recipient@example.test",
    )
    app = create_app(settings)
    factory = app.state.session_factory
    delivered = []
    email_delivered = []

    def send(token: str, chat_id: str, text: str) -> None:
        delivered.append((chat_id, text))
        if len(delivered) == 1:
            raise TimeoutError

    monkeypatch.setattr(alerts, "_send_telegram", send)
    monkeypatch.setattr(
        alerts, "_send_email", lambda _settings, text, _recipient: email_delivered.append(text)
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            tokens = await _login(client, phone=f"+7904{uuid4().int % 10_000_000:07d}")
            response = await client.post(
                "/api/v1/support/tickets",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                json={"kind": "chat", "subject": "private subject", "body": "private body"},
            )
            assert response.status_code == 200
            ticket_id = UUID(response.json()["id"])
        async with factory() as session:
            alert = await session.scalar(
                select(SupportAlert).where(
                    SupportAlert.ticket_id == ticket_id, SupportAlert.channel == "telegram"
                )
            )
            assert alert is not None
            # Make the test independent of queued records from earlier runs.
            alert.due_at = datetime.now(UTC) - timedelta(days=365)
            await session.commit()
        assert await alerts.deliver_one(factory, settings)
        async with factory() as session:
            alert = await session.scalar(
                select(SupportAlert).where(
                    SupportAlert.ticket_id == ticket_id, SupportAlert.channel == "telegram"
                )
            )
            assert alert is not None
            assert alert.attempts == 1
            assert alert.sent_at is None
            assert alert.due_at > datetime.now(UTC)
            alert.due_at = datetime.now(UTC) - timedelta(days=365)
            await session.commit()
        assert await alerts.deliver_one(factory, settings)
        async with factory() as session:
            alert = await session.scalar(
                select(SupportAlert).where(
                    SupportAlert.ticket_id == ticket_id, SupportAlert.channel == "telegram"
                )
            )
            assert alert is not None
            assert alert.attempts == 2
            assert alert.sent_at is not None
        assert await alerts.deliver_one(factory, settings)
        assert not await alerts.deliver_one(factory, settings)
        assert len(email_delivered) == 1
        assert email_delivered[0] == delivered[0][1]
        assert len(delivered) == 2
        assert delivered[0] == delivered[1]
        assert str(ticket_id) in delivered[0][1]
        assert "private subject" in delivered[0][1]
        assert "private body" in delivered[0][1]
    finally:
        await app.state.redis.aclose()
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_vk_recipients_retry_independently(monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from tourism_backend.modules.support.application import alerts
    from tourism_backend.modules.support.infrastructure.models import SupportAlert

    if not await _deps_available():
        pytest.fail("PostgreSQL and Redis required")
    settings = Settings(
        app_env="test",
        database_url=DATABASE_URL,
        database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
        redis_url=REDIS_URL,
        auth_otp_accept_any=True,
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
        support_alert_batch_seconds=0,
        support_alert_channel="vk",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_vk_token="fixture-secret",
        support_alert_vk_peer_ids=[123, 456],
    )
    app = create_app(settings)
    attempts = {123: 0, 456: 0}

    def send(_settings, _ticket_id, peer_id, text):
        attempts[peer_id] += 1
        assert "private subject" in text
        assert "private body" in text
        if peer_id == 456 and attempts[peer_id] == 1:
            raise TimeoutError("synthetic transport failure")

    monkeypatch.setattr(alerts, "_send_vk", send)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            tokens = await _login(client, phone=f"+7904{uuid4().int % 10_000_000:07d}")
            response = await client.post(
                "/api/v1/support/tickets",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                json={"kind": "app_error", "subject": "private subject", "body": "private body"},
            )
            assert response.status_code == 200, response.text
            ticket = UUID(response.json()["messages"][0]["id"])
        async with app.state.session_factory() as session:
            for peer in (123, 456):
                row = await session.get(SupportAlert, (ticket, f"vk:{peer}"))
                assert row is not None
                row.due_at = datetime.now(UTC) - timedelta(days=365)
            await session.commit()
        assert await alerts.deliver_one(app.state.session_factory, settings)
        assert await alerts.deliver_one(app.state.session_factory, settings)
        async with app.state.session_factory() as session:
            first = await session.get(SupportAlert, (ticket, "vk:123"))
            second = await session.get(SupportAlert, (ticket, "vk:456"))
            assert first.sent_at is not None
            assert second.sent_at is None
            second.due_at = datetime.now(UTC) - timedelta(days=365)
            await session.commit()
        assert await alerts.deliver_one(app.state.session_factory, settings)
        assert attempts == {123: 1, 456: 2}
        assert not await alerts.deliver_one(app.state.session_factory, settings)
    finally:
        await app.state.redis.aclose()
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_email_alert_followups_and_retries_are_independent(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from tourism_backend.modules.support.application import alerts
    from tourism_backend.modules.support.infrastructure.models import SupportAlert

    settings = Settings(
        app_env="test",
        database_url=DATABASE_URL,
        database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
        redis_url=REDIS_URL,
        auth_otp_accept_any=True,
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
        support_alert_batch_seconds=0,
        support_alert_channel="email",
        support_alert_admin_origin="https://ops.example.test",
        support_alert_email_to="a@example.test,b@example.test",
        support_alert_smtp_host="smtp.example.test",
        support_alert_smtp_user="ops",
        support_alert_smtp_password="fixture",
        support_alert_email_from="ops@example.test",
    )
    app = create_app(settings)
    attempts = {"a@example.test": [], "b@example.test": []}

    def send(_settings, body, recipient):
        attempts[recipient].append(body)
        if recipient == "b@example.test" and len(attempts[recipient]) == 1:
            raise TimeoutError

    monkeypatch.setattr(alerts, "_send_email", send)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            tokens = await _login(client, phone=f"+7904{uuid4().int % 10_000_000:07d}")
            headers = {"Authorization": f"Bearer {tokens['access_token']}"}
            response = await client.post(
                "/api/v1/support/tickets",
                headers=headers,
                json={"kind": "chat", "subject": "test mail", "body": "first user message"},
            )
            assert response.status_code == 200
            ticket_id = response.json()["id"]
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert len(attempts["a@example.test"]) == 1
            assert len(attempts["b@example.test"]) == 1
            async with app.state.session_factory() as session:
                rows = (
                    await session.scalars(
                        select(SupportAlert).where(SupportAlert.ticket_id == UUID(ticket_id))
                    )
                ).all()
                pending = [row for row in rows if row.sent_at is None]
                assert len(pending) == 1
                pending[0].due_at = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert len(attempts["a@example.test"]) == 1
            assert len(attempts["b@example.test"]) == 2
            response = await client.post(
                f"/api/v1/support/tickets/{ticket_id}/messages",
                headers=headers,
                json={"body": "followup user message"},
            )
            assert response.status_code == 200
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert not await alerts.deliver_one(app.state.session_factory, settings)
            for bodies in attempts.values():
                assert "followup user message" in bodies[-1]
                assert "новое сообщение в поддержку" in bodies[-1]
                assert "first user message" not in bodies[-1]
                assert f"/admin/support-ticket/details/{ticket_id}" in bodies[-1]
    finally:
        await app.state.redis.aclose()
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_support_alert_batches_burst_without_extending_window(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from tourism_backend.modules.support.application import alerts, service
    from tourism_backend.modules.support.infrastructure.models import SupportAlert

    class Clock(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(service, "datetime", Clock)
    monkeypatch.setattr(alerts, "datetime", Clock)
    start = Clock.current
    settings = Settings(
        app_env="test",
        database_url=DATABASE_URL,
        database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
        redis_url=REDIS_URL,
        auth_otp_accept_any=True,
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
        support_alert_channel="email",
        support_alert_batch_seconds=45,
        support_alert_admin_origin="https://ops.example.test",
        support_alert_email_to="a@example.test,b@example.test",
        support_alert_smtp_host="smtp.example.test",
        support_alert_smtp_user="ops",
        support_alert_smtp_password="fixture",
        support_alert_email_from="ops@example.test",
    )
    app = create_app(settings)
    sent = {"a@example.test": [], "b@example.test": []}

    def send(_settings, body, recipient):
        sent[recipient].append(body)
        if recipient == "b@example.test" and len(sent[recipient]) == 1:
            raise TimeoutError

    monkeypatch.setattr(alerts, "_send_email", send)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            tokens = await _login(client, phone=f"+7904{uuid4().int % 10_000_000:07d}")
            headers = {"Authorization": f"Bearer {tokens['access_token']}"}
            response = await client.post(
                "/api/v1/support/tickets",
                headers=headers,
                json={"kind": "chat", "subject": "burst test", "body": "part 0"},
            )
            assert response.status_code == 200
            ticket_id = response.json()["id"]
            for index in range(1, 5):
                Clock.current = start + timedelta(seconds=index * 8)
                response = await client.post(
                    f"/api/v1/support/tickets/{ticket_id}/messages",
                    headers=headers,
                    json={"body": f"part {index}"},
                )
                assert response.status_code == 200
            assert not await alerts.deliver_one(app.state.session_factory, settings)
            async with app.state.session_factory() as session:
                rows = (
                    await session.scalars(
                        select(SupportAlert).where(SupportAlert.ticket_id == UUID(ticket_id))
                    )
                ).all()
                assert len(rows) == 10
                assert len({row.batch_id for row in rows}) == 1
                assert {row.due_at for row in rows} == {start + timedelta(seconds=45)}
            Clock.current = start + timedelta(seconds=46)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert not await alerts.deliver_one(app.state.session_factory, settings)
            assert len(sent["a@example.test"]) == 1
            assert len(sent["b@example.test"]) == 1
            assert "Сообщения пользователя: 5" in sent["a@example.test"][0]
            for index in range(5):
                assert f"part {index}" in sent["a@example.test"][0]
            # A new message after a failed send must not change that frozen batch.
            Clock.current = start + timedelta(seconds=47)
            response = await client.post(
                f"/api/v1/support/tickets/{ticket_id}/messages",
                headers=headers,
                json={"body": "later separate message"},
            )
            assert response.status_code == 200
            Clock.current = start + timedelta(seconds=80)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert len(sent["a@example.test"]) == 1
            assert sent["b@example.test"][0] == sent["b@example.test"][1]
            assert "later separate message" not in sent["b@example.test"][1]
            Clock.current = start + timedelta(seconds=93)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert await alerts.deliver_one(app.state.session_factory, settings)
            assert not await alerts.deliver_one(app.state.session_factory, settings)
            assert len(sent["a@example.test"]) == 2
            assert "later separate message" in sent["a@example.test"][-1]
    finally:
        await app.state.redis.aclose()
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_support_attachment_admin_permission_and_ticket_binding() -> None:
    from tourism_backend.modules.admin.application.passwords import hash_password
    from tourism_backend.modules.admin.infrastructure.models import AdminPrincipal, AdminRoleBinding

    settings = Settings(
        app_env="test",
        database_url=DATABASE_URL,
        database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
        redis_url=REDIS_URL,
        auth_otp_accept_any=True,
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
        admin_enabled=True,
        admin_session_secret="test-private-media-session-secret-32chars!!",
    )
    app = create_app(settings)
    password = "synthetic-private-media-password"
    logins = {}
    try:
        async with app.state.session_factory() as session:
            for role in ("content_manager", "support"):
                principal = AdminPrincipal(
                    id=uuid4(),
                    login=f"media-{role}-{uuid4().hex[:8]}",
                    password_hash=hash_password(password),
                    is_active=True,
                )
                session.add(principal)
                await session.flush()
                session.add(AdminRoleBinding(principal_id=principal.id, role=role))
                logins[role] = principal.login
            await session.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as owner:
            tokens = await _login(owner, phone=f"+7904{uuid4().int % 10_000_000:07d}")
            headers = {"Authorization": f"Bearer {tokens['access_token']}"}
            created = await owner.post(
                "/api/v1/support/tickets",
                headers=headers,
                json={
                    "kind": "chat",
                    "subject": "Synthetic attachment",
                    "body": "Synthetic test only",
                },
            )
            assert created.status_code == 200
            ticket_id = created.json()["id"]
            uploaded = await owner.post(
                f"/api/v1/support/tickets/{ticket_id}/attachments",
                headers=headers,
                files={"file": ("test.png", _png_bytes(), "image/png")},
            )
            assert uploaded.status_code == 200
            attachment_id = uploaded.json()["id"]
            url = f"/admin/support-ticket/attachments/{ticket_id}/{attachment_id}"
            for role, expected in (("content_manager", 403), ("support", 200)):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as admin:
                    login = await admin.post(
                        "/admin/login",
                        headers={"Origin": "http://test"},
                        data={"username": logins[role], "password": password},
                        follow_redirects=False,
                    )
                    assert login.status_code in {302, 303}, login.text
                    downloaded = await admin.get(url, follow_redirects=False)
                    assert downloaded.status_code == expected
                    if expected == 200:
                        assert downloaded.content
                        assert downloaded.headers["cache-control"] == "private, no-store"
                        wrong_ticket = await admin.get(
                            f"/admin/support-ticket/attachments/{uuid4()}/{attachment_id}"
                        )
                        assert wrong_ticket.status_code == 404
                        malformed = await admin.get(
                            f"/admin/support-ticket/attachments/not-a-uuid/{attachment_id}"
                        )
                        assert malformed.status_code == 404
    finally:
        await app.state.redis.aclose()
        await app.state.engine.dispose()
