"""Ops admin (/admin SQLAdmin) security regressions."""

from __future__ import annotations

import io
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from tourism_backend.config import Settings, validate_settings
from tourism_backend.db.redis import create_redis_client
from tourism_backend.main import create_app
from tourism_backend.modules.admin.application.bootstrap import ensure_bootstrap_admin
from tourism_backend.modules.admin.application.passwords import hash_password, verify_password
from tourism_backend.modules.admin.application.support_ops import operator_reply
from tourism_backend.modules.admin.infrastructure.models import AdminAuditEvent
from tourism_backend.modules.admin.presentation.views import register_views
from tourism_backend.modules.identity.infrastructure.models import AuthOtpChallenge, SmsDeliveryJob
from tourism_backend.modules.notifications.infrastructure.models import Notification
from tourism_backend.modules.support.infrastructure.models import SupportTicket

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://tourism:local-tourism-password@localhost:5433/tourism",
)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6380/0")

_ADMIN_LOGIN = "ops-test"
_ADMIN_PASSWORD = "test-admin-password-ok"


async def _deps_available() -> bool:
    try:
        engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            await conn.execute(text("SELECT 1 FROM admin_principals LIMIT 1"))
        await engine.dispose()
        redis = create_redis_client(Settings(redis_url=REDIS_URL))
        await redis.ping()
        await redis.aclose()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture
async def admin_client() -> AsyncIterator[AsyncClient]:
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
        auth_otp_store_debug_code=True,
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
        admin_enabled=True,
        admin_session_secret="test-admin-session-secret-32chars!!",
        admin_bootstrap_login=_ADMIN_LOGIN,
        admin_bootstrap_password=_ADMIN_PASSWORD,
    )
    app = create_app(settings)
    await ensure_bootstrap_admin(app.state.session_factory, settings)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await app.state.redis.aclose()
    await app.state.engine.dispose()


def test_argon2id_password_roundtrip() -> None:
    hashed = hash_password("correct-horse-battery")
    assert hashed.startswith("$argon2id$")
    assert verify_password("correct-horse-battery", hashed)
    assert not verify_password("wrong-password", hashed)


def test_validate_settings_rejects_placeholder_admin_session_in_production() -> None:
    settings = Settings(
        app_env="production",
        database_url="postgresql+asyncpg://tourism:prod-db-secret-value@db:5432/tourism",
        database_url_sync="postgresql+psycopg://tourism:prod-db-secret-value@db:5432/tourism",
        redis_url="redis://redis:6379/0",
        jwt_signing_key="production-jwt-signing-key-at-least-32",
        admin_session_secret="local-admin-session-secret-dev-only",
    )
    with pytest.raises(RuntimeError, match="admin session secret"):
        validate_settings(settings)


def test_otp_admin_view_never_lists_code_digest() -> None:
    class _FakeAdmin:
        def __init__(self) -> None:
            self.views: list[object] = []

        def add_view(self, view: object) -> None:
            self.views.append(view)

    admin = _FakeAdmin()
    register_views(admin, Settings(app_env="test", auth_otp_store_debug_code=True))
    otp_view = next(v for v in admin.views if getattr(v, "model", None) is AuthOtpChallenge)
    listed = list(otp_view.column_list)  # type: ignore[attr-defined]
    assert AuthOtpChallenge.code_digest not in listed
    assert AuthOtpChallenge.debug_code in listed
    details_excluded = list(otp_view.column_details_exclude_list)  # type: ignore[attr-defined]
    assert AuthOtpChallenge.code_digest in details_excluded
    assert otp_view.column_default_sort == (AuthOtpChallenge.created_at, True)  # type: ignore[attr-defined]
    filter_names = {getattr(f, "parameter_name", None) for f in otp_view.column_filters}  # type: ignore[attr-defined]
    assert "phone_e164" in filter_names
    assert "user_id" in filter_names

    sms_view = next(v for v in admin.views if getattr(v, "model", None) is SmsDeliveryJob)
    sms_columns = list(sms_view.column_list)  # type: ignore[attr-defined]
    sms_details_excluded = list(sms_view.column_details_exclude_list)  # type: ignore[attr-defined]
    for column in (SmsDeliveryJob.plaintext_code, SmsDeliveryJob.encrypted_code):
        assert column not in sms_columns
        assert column in sms_details_excluded

    admin_prodish = _FakeAdmin()
    register_views(
        admin_prodish,
        Settings(app_env="test", auth_otp_store_debug_code=False),
    )
    otp_hidden = next(
        v for v in admin_prodish.views if getattr(v, "model", None) is AuthOtpChallenge
    )
    assert AuthOtpChallenge.debug_code not in list(otp_hidden.column_list)  # type: ignore[attr-defined]


def test_user_admin_allows_edit_and_shows_media_formatters() -> None:
    from tourism_backend.modules.admin.presentation.views import UserAdmin
    from tourism_backend.modules.identity.infrastructure.models import User

    assert UserAdmin.can_edit is True
    assert User.display_name in UserAdmin.column_formatters
    assert User.id in UserAdmin.column_formatters
    assert User.travel_points not in UserAdmin.form_columns
    assert User.travel_points in UserAdmin.column_list
    assert User.is_expert in UserAdmin.form_columns
    assert UserAdmin.grant_expert._action is True
    assert UserAdmin.revoke_expert._action is True


def test_review_admin_renders_only_safe_same_origin_photos() -> None:
    from types import SimpleNamespace

    from tourism_backend.modules.admin.presentation.formatters import (
        format_review_media_gallery,
    )
    from tourism_backend.modules.admin.presentation.views import RouteReviewAdmin
    from tourism_backend.modules.routes.infrastructure.models import RouteReview

    review_id = uuid4()
    request = SimpleNamespace(
        state=SimpleNamespace(
            review_media={
                review_id: [
                    "/media/reviews/safe/photo.webp",
                    "javascript:alert(1)",
                    "/media/../secret",
                ]
            }
        )
    )
    rendered = str(
        format_review_media_gallery(SimpleNamespace(id=review_id), RouteReview.id, request)
    )
    assert RouteReview.id in RouteReviewAdmin.column_formatters
    assert "/media/reviews/safe/photo.webp" in rendered
    assert "javascript:" not in rendered
    assert "../" not in rendered


@pytest.mark.asyncio
async def test_expert_status_notifications_have_inbox_and_push_safe_payloads() -> None:
    from types import SimpleNamespace

    from tourism_backend.modules.notifications.application import (
        service as notifications_service,
    )

    added: list[Notification] = []
    session = SimpleNamespace(add=added.append)
    user_id = uuid4()
    granted = await notifications_service.create_expert_status_notification(
        session,
        user_id=user_id,
        is_expert=True,
    )
    revoked = await notifications_service.create_expert_status_notification(
        session,
        user_id=user_id,
        is_expert=False,
    )

    assert added == [granted, revoked]
    assert granted.kind == "expert_granted"
    assert granted.title == "Вы стали экспертом"
    assert revoked.kind == "expert_revoked"
    assert granted.target_type == revoked.target_type == "user"
    assert granted.target_id == revoked.target_id == user_id


def test_support_ticket_admin_sorts_and_flags_awaiting_reply() -> None:
    from tourism_backend.modules.admin.presentation.filters import AwaitingOperatorReplyFilter
    from tourism_backend.modules.admin.presentation.formatters import format_ticket_awaiting
    from tourism_backend.modules.admin.presentation.views import SupportTicketAdmin
    from tourism_backend.modules.support.infrastructure.models import SupportTicket

    assert SupportTicket.last_message_at in SupportTicketAdmin.column_sortable_list
    assert SupportTicketAdmin.column_default_sort == (SupportTicket.last_message_at, True)
    assert any(
        isinstance(f, AwaitingOperatorReplyFilter) for f in SupportTicketAdmin.column_filters
    )

    awaiting = format_ticket_awaiting(
        __import__("types").SimpleNamespace(status="open", last_human_author="user"),
        None,
    )
    assert "Ждёт ответа" in str(awaiting)
    assert "ct-ticket-awaiting" in str(awaiting)
    answered = format_ticket_awaiting(
        __import__("types").SimpleNamespace(status="open", last_human_author="operator"),
        None,
    )
    assert "Отвечено" in str(answered)


def test_admin_moscow_datetime_formatter() -> None:
    from datetime import UTC, datetime

    from tourism_backend.modules.admin.presentation.datetime_fmt import (
        format_moscow_datetime,
        format_moscow_plain,
        to_moscow,
    )

    utc = datetime(2026, 8, 3, 10, 0, 0, 123456, tzinfo=UTC)
    msk = to_moscow(utc)
    assert msk.hour == 13  # UTC+3
    assert msk.microsecond == 0
    rendered = str(format_moscow_datetime(utc))
    assert "МСК" in rendered
    assert "2026-08-03 13:00:00" in rendered
    assert ".123456" not in rendered
    assert format_moscow_plain(utc) == "2026-08-03 13:00:00 МСК"


def test_support_ticket_chat_reply_is_exposed_not_model_create() -> None:
    from pathlib import Path

    from tourism_backend.modules.admin.presentation.views import SupportTicketAdmin

    reply = SupportTicketAdmin.post_reply
    assert getattr(reply, "_exposed", False) is True
    assert getattr(reply, "_path", None) == "/reply/{pk}"
    assert "POST" in getattr(reply, "_methods", [])

    messages = SupportTicketAdmin.list_messages
    assert getattr(messages, "_exposed", False) is True
    assert getattr(messages, "_path", None) == "/messages/{pk}"
    assert "GET" in getattr(messages, "_methods", [])

    template = (
        Path(__file__).resolve().parents[2]
        / "src/tourism_backend/modules/admin/theme/templates/sqladmin/support_chat.html"
    ).read_text(encoding="utf-8")
    assert "view-support-ticket-post_reply" in template
    assert "view-support-ticket-list_messages" in template
    assert "setInterval" in template
    assert "escapeHtml" in template
    assert "admin:create" not in template
    assert "support-message" not in template


def test_media_formatter_rejects_unsafe_urls() -> None:
    from tourism_backend.modules.admin.presentation.formatters import _safe_media_url

    assert _safe_media_url("/media/profiles/x.webp") == "/media/profiles/x.webp"
    assert _safe_media_url("javascript:alert(1)") is None
    assert _safe_media_url("/media/../etc/passwd") is None
    assert _safe_media_url("https://evil.example/a.png") is None


def test_admin_formatters_escape_and_render_media() -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from starlette.requests import Request

    from tourism_backend.modules.admin.presentation.formatters import (
        format_admin_role,
        format_debug_code,
        format_message_author,
        format_ticket_kind,
        format_ticket_status,
        format_user_avatar_name,
        format_user_cover,
        format_user_id_peek,
    )

    assert "Открыт" in str(format_ticket_status(SimpleNamespace(status="open"), None))
    assert "Чат" in str(format_ticket_kind(SimpleNamespace(kind="chat"), None))
    assert "Оператор" in str(format_message_author(SimpleNamespace(author="operator"), None))
    assert "Admin" in str(format_admin_role(SimpleNamespace(role="admin"), None))
    assert "—" in str(format_debug_code(SimpleNamespace(debug_code=None), None))
    assert "1234" in str(format_debug_code(SimpleNamespace(debug_code="1234"), None))

    uid = uuid4()
    peek = str(format_user_id_peek(SimpleNamespace(user_id=uid), None))
    assert str(uid) in peek
    assert "ct-user-peek" in peek or "ct-entity-link" in peek
    assert "—" in str(format_user_id_peek(SimpleNamespace(user_id=None), None))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 123),
        "server": ("test", 80),
    }
    request = Request(scope)
    request.state.user_media = {
        uid: {"avatar": "/media/a.webp", "cover": "/media/c.webp"},
    }
    user = SimpleNamespace(id=uid, display_name="Ada")
    avatar_html = str(format_user_avatar_name(user, "display_name", request))
    assert "/media/a.webp" in avatar_html
    assert "Ada" in avatar_html
    cover_html = str(format_user_cover(user, "id", request))
    assert "/media/c.webp" in cover_html

    empty_req = Request(scope)
    empty_req.state.user_media = {}
    assert "ct-user-avatar-fallback" in str(
        format_user_avatar_name(user, "display_name", empty_req)
    )
    assert "нет баннера" in str(format_user_cover(user, "id", empty_req))


@pytest.mark.asyncio
async def test_otp_linked_user_id_filter_builds_query() -> None:
    from uuid import uuid4

    from sqlalchemy import select

    from tourism_backend.modules.admin.presentation.filters import OtpLinkedUserIdFilter
    from tourism_backend.modules.identity.infrastructure.models import AuthOtpChallenge

    filt = OtpLinkedUserIdFilter()
    base = select(AuthOtpChallenge)
    assert await filt.get_filtered_query(base, "equals", "", AuthOtpChallenge) is base
    bad = await filt.get_filtered_query(base, "equals", "not-a-uuid", AuthOtpChallenge)
    assert bad is not base
    uid = uuid4()
    ok = await filt.get_filtered_query(base, "equals", str(uid), AuthOtpChallenge)
    compiled = str(ok.compile(compile_kwargs={"literal_binds": False}))
    assert "phone_e164" in compiled.lower() or "users" in compiled.lower()
    contains = await filt.get_filtered_query(base, "contains", str(uid)[:8], AuthOtpChallenge)
    assert contains is not base
    starts = await filt.get_filtered_query(base, "starts_with", str(uid)[:4], AuthOtpChallenge)
    assert starts is not base
    assert filt.get_operation_options_for_model(AuthOtpChallenge)
    assert await filt.lookups(None, AuthOtpChallenge, None) == []  # type: ignore[arg-type]
    assert await filt.get_filtered_query(base, "unknown", "x", AuthOtpChallenge) is base
    assert "—" in str(
        __import__(
            "tourism_backend.modules.admin.presentation.formatters",
            fromlist=["format_user_cover"],
        ).format_user_cover(__import__("types").SimpleNamespace(id="nope"), "id", None)
    )


@pytest.mark.asyncio
async def test_admin_unauthenticated_redirects_to_login() -> None:
    settings = Settings(
        app_env="test",
        admin_enabled=True,
        admin_session_secret="test-admin-session-secret-32chars!!",
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
    )
    app = create_app(settings)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/admin/", follow_redirects=False)
    await app.state.redis.aclose()
    await app.state.engine.dispose()
    assert response.status_code in {302, 303}
    assert "/admin/login" in response.headers.get("location", "")


@pytest.mark.asyncio
async def test_admin_rejects_mutating_request_without_origin() -> None:
    settings = Settings(
        app_env="test",
        admin_enabled=True,
        admin_session_secret="test-admin-session-secret-32chars!!",
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
    )
    app = create_app(settings)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/admin/login",
            data={"username": "x", "password": "y"},
        )
    await app.state.redis.aclose()
    await app.state.engine.dispose()
    assert response.status_code == 403
    assert "CSRF" in response.text


@pytest.mark.asyncio
async def test_admin_rejects_cross_site_fetch_even_with_matching_host_hint() -> None:
    settings = Settings(
        app_env="test",
        admin_enabled=True,
        admin_session_secret="test-admin-session-secret-32chars!!",
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
    )
    app = create_app(settings)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/admin/login",
            data={"username": "x", "password": "y"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
    await app.state.redis.aclose()
    await app.state.engine.dispose()
    assert response.status_code == 403
    assert "CSRF" in response.text


@pytest.mark.asyncio
async def test_admin_accepts_same_origin_sec_fetch_without_origin(
    admin_client: AsyncClient,
) -> None:
    """Browsers behind Referrer-Policy: no-referrer may omit Origin/Referer."""
    response = await admin_client.post(
        "/admin/login",
        data={"username": "x", "password": "y"},
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    # CSRF passed; login itself fails with bad credentials (400 from SQLAdmin).
    assert response.status_code != 403
    assert "CSRF" not in response.text


@pytest.mark.asyncio
async def test_admin_login_links_use_forwarded_https() -> None:
    settings = Settings(
        app_env="test",
        admin_enabled=True,
        admin_session_secret="test-admin-session-secret-32chars!!",
        jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
    )
    app = create_app(settings)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/admin/login",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "api.example.test",
            },
        )
    await app.state.redis.aclose()
    await app.state.engine.dispose()
    assert response.status_code == 200
    # ProxyHeadersMiddleware rewrites scheme from X-Forwarded-Proto.
    assert "https://test/admin/statics/" in response.text
    assert 'action="/admin/login"' in response.text
    assert 'href="http://test/admin/statics/' not in response.text
    assert 'name="referrer" content="same-origin"' in response.text
    assert "crimeatrip-admin.css" in response.text
    assert "КРЫМТРИП" in response.text
    assert "ct-login" in response.text


@pytest.mark.asyncio
async def test_mobile_jwt_does_not_authenticate_admin(admin_client: AsyncClient) -> None:
    # Obtain a mobile access token.
    phone = f"+7903{uuid4().int % 10_000_000:07d}"
    req = await admin_client.post(
        "/api/v1/auth/otp/request",
        json={"display_name": "Mobile", "phone": phone},
    )
    assert req.status_code == 204, req.text
    verify = await admin_client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    assert verify.status_code == 200, verify.text
    access = verify.json()["access_token"]

    response = await admin_client.get(
        "/admin/user/list",
        headers={"Authorization": f"Bearer {access}"},
        follow_redirects=False,
    )
    assert response.status_code in {302, 303}
    assert "/admin/login" in response.headers.get("location", "")


@pytest.mark.asyncio
async def test_admin_login_creates_expiring_session_and_logout_removes_it(
    admin_client: AsyncClient,
) -> None:
    from tourism_backend.modules.admin.presentation.auth import ADMIN_SESSION_MAX_AGE

    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers={"Origin": "http://test"},
        follow_redirects=False,
    )
    assert login.headers["location"].endswith("/admin/")
    assert f"Max-Age={ADMIN_SESSION_MAX_AGE}" in login.headers["set-cookie"]
    assert (await admin_client.get("/admin/user/list")).status_code == 200

    store = create_redis_client(Settings(redis_url=REDIS_URL))
    try:
        active_keys = {key async for key in store.scan_iter("admin:session:*")}
        ttls = [await store.ttl(key) for key in active_keys]
        assert any(0 < ttl <= ADMIN_SESSION_MAX_AGE for ttl in ttls)

        logout = await admin_client.get("/admin/logout", follow_redirects=False)
        assert logout.status_code == 302
        assert "session=null" in logout.headers["set-cookie"]
        remaining_keys = {key async for key in store.scan_iter("admin:session:*")}
        assert len(active_keys - remaining_keys) == 1
    finally:
        await store.aclose()
    denied = await admin_client.get("/admin/user/list", follow_redirects=False)
    assert denied.headers["location"].endswith("/admin/login")


@pytest.mark.asyncio
async def test_admin_login_otp_list_and_operator_reply(admin_client: AsyncClient) -> None:
    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text

    otp_list = await admin_client.get("/admin/auth-otp-challenge/list", headers=headers)
    assert otp_list.status_code == 200, otp_list.text
    assert "code_digest" not in otp_list.text
    otp_filtered = await admin_client.get(
        "/admin/auth-otp-challenge/list",
        params={"phone_e164": "+7", "phone_e164_op": "contains"},
        headers=headers,
    )
    assert otp_filtered.status_code == 200, otp_filtered.text

    # Create a support ticket as a mobile user, then reply as operator via service.
    phone = f"+7904{uuid4().int % 10_000_000:07d}"
    await admin_client.post(
        "/api/v1/auth/otp/request",
        json={"display_name": "User", "phone": phone},
    )
    verify = await admin_client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    access = verify.json()["access_token"]
    me = await admin_client.get(
        "/api/v1/me",
        headers={"Authorization": f"Bearer {access}"},
    )
    assert me.status_code == 200, me.text
    user_id = me.json()["id"]

    users_list = await admin_client.get("/admin/user/list", headers=headers)
    assert users_list.status_code == 200, users_list.text
    assert "ct-user-profile-cell" in users_list.text or "User" in users_list.text

    user_details = await admin_client.get(f"/admin/user/details/{user_id}", headers=headers)
    assert user_details.status_code == 200, user_details.text

    # travel_points must remain auto-managed (posted value ignored).
    from tourism_backend.modules.identity.infrastructure.models import User

    app = admin_client._transport.app  # type: ignore[attr-defined]
    async with app.state.session_factory() as session:
        before = await session.get(User, UUID(user_id))
        assert before is not None
        points_before = before.travel_points

    edit = await admin_client.post(
        f"/admin/user/edit/{user_id}",
        data={
            "display_name": "User Edited",
            "phone_e164": phone,
            "travel_points": "999999",
            "notify_push_enabled": "y",
            "notify_sms_enabled": "",
            "notify_haptics_enabled": "y",
        },
        headers=headers,
        follow_redirects=False,
    )
    assert edit.status_code in {302, 303, 200}, edit.text

    async with app.state.session_factory() as session:
        after = await session.get(User, UUID(user_id))
        assert after is not None
        assert after.display_name == "User Edited"
        assert after.travel_points == points_before

    # A real browser posts multipart with every file field, an empty one
    # as `filename=""`; httpx would drop that, so the body is built by hand.
    import io

    from PIL import Image

    from tourism_backend.modules.media.application.service import resolve_urls

    def browser_form(avatar: bytes | None) -> tuple[bytes, str]:
        boundary = "----ctAdminUpload"
        parts = [
            ("display_name", None, b"User Edited"),
            ("phone_e164", None, phone.encode()),
            ("notify_push_enabled", None, b"y"),
            ("avatar_file", "avatar.png" if avatar else "", avatar or b""),
            ("cover_file", "", b""),
        ]
        body = b""
        for name, filename, payload in parts:
            body += f"--{boundary}\r\n".encode()
            if filename is None:
                body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            else:
                body += (
                    f'Content-Disposition: form-data; name="{name}"; '
                    f'filename="{filename}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n"
                ).encode()
            body += payload + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        return body, f"multipart/form-data; boundary={boundary}"

    async def current_avatar() -> str | None:
        async with app.state.session_factory() as session:
            urls = await resolve_urls(
                session, entity_type="user", entity_ids=[UUID(user_id)], role="avatar"
            )
        return urls.get(UUID(user_id))

    avatar_before = await current_avatar()
    png = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 80, 40)).save(png, format="PNG")
    body, content_type = browser_form(png.getvalue())
    with_photo = await admin_client.post(
        f"/admin/user/edit/{user_id}",
        content=body,
        headers={**headers, "Content-Type": content_type},
        follow_redirects=False,
    )
    assert with_photo.status_code in {302, 303}, with_photo.text
    avatar_after = await current_avatar()
    assert avatar_after
    assert avatar_after != avatar_before

    body, content_type = browser_form(None)
    no_photo = await admin_client.post(
        f"/admin/user/edit/{user_id}",
        content=body,
        headers={**headers, "Content-Type": content_type},
        follow_redirects=False,
    )
    assert no_photo.status_code in {302, 303}, no_photo.text
    assert await current_avatar() == avatar_after

    user_edit_page = await admin_client.get(f"/admin/user/edit/{user_id}", headers=headers)
    assert user_edit_page.status_code == 200, user_edit_page.text
    assert "avatar_file" in user_edit_page.text
    assert "cover_file" in user_edit_page.text
    assert 'name="travel_points"' not in user_edit_page.text

    tickets_list = await admin_client.get("/admin/support-ticket/list", headers=headers)
    assert tickets_list.status_code == 200, tickets_list.text

    ticket_resp = await admin_client.post(
        "/api/v1/support/tickets",
        headers={"Authorization": f"Bearer {access}"},
        json={
            "kind": "chat",
            "subject": "Admin reply test",
            "body": "Need help from ops",
        },
    )
    assert ticket_resp.status_code in {200, 201}, ticket_resp.text
    ticket_id = ticket_resp.json()["id"]

    awaiting_list = await admin_client.get(
        "/admin/support-ticket/list",
        params={"awaiting_reply": "1"},
        headers=headers,
    )
    assert awaiting_list.status_code == 200, awaiting_list.text
    assert "Ждёт ответа" in awaiting_list.text or ticket_id[:8] in awaiting_list.text
    assert "МСК" in awaiting_list.text

    from tourism_backend.api.errors import AppError
    from tourism_backend.modules.admin.infrastructure.models import AdminPrincipal

    async with app.state.session_factory() as session:
        principal = (
            await session.execute(
                select(AdminPrincipal).where(AdminPrincipal.login == _ADMIN_LOGIN)
            )
        ).scalar_one()
        with pytest.raises(AppError) as too_long:
            await operator_reply(
                session,
                ticket_id=UUID(ticket_id),
                body="x" * 4001,
                actor_id=principal.id,
            )
        assert too_long.value.status_code == 400

        message = await operator_reply(
            session,
            ticket_id=UUID(ticket_id),
            body="Ops here — we see your request.",
            actor_id=principal.id,
            ip="127.0.0.1",
        )
        assert message.author == "operator"
        audit = (
            await session.execute(
                select(AdminAuditEvent)
                .where(AdminAuditEvent.action == "support.reply")
                .order_by(AdminAuditEvent.created_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert audit.entity_id == ticket_id
        notification = (
            await session.execute(
                select(Notification)
                .where(
                    Notification.kind == "support_reply",
                    Notification.target_id == UUID(ticket_id),
                )
                .order_by(Notification.created_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert notification.target_type == "support_ticket"
        assert notification.is_read is False

        ticket = await session.get(SupportTicket, UUID(ticket_id))
        assert ticket is not None
        assert ticket.updated_at <= datetime.now(UTC)

    chat = await admin_client.get(
        f"/admin/support-ticket/details/{ticket_id}",
        headers=headers,
    )
    assert chat.status_code == 200, chat.text
    assert "ct-chat-shell" in chat.text
    assert "Need help from ops" in chat.text
    assert "Ops here" in chat.text
    assert f"/admin/support-ticket/reply/{ticket_id}" in chat.text
    assert "/admin/support-message/create" not in chat.text

    # Compose box posts into the ticket chat route (not model create).
    compose = await admin_client.post(
        f"/admin/support-ticket/reply/{ticket_id}",
        data={"body": "Chat compose reply from ops"},
        headers=headers,
        follow_redirects=False,
    )
    assert compose.status_code in {302, 303}, compose.text
    assert f"/admin/support-ticket/details/{ticket_id}" in compose.headers.get("location", "")

    chat_after = await admin_client.get(
        f"/admin/support-ticket/details/{ticket_id}",
        headers=headers,
    )
    assert chat_after.status_code == 200, chat_after.text
    assert "Chat compose reply from ops" in chat_after.text
    assert f"/admin/support-ticket/messages/{ticket_id}" in chat_after.text
    assert "ct-chat-live" in chat_after.text

    live = await admin_client.get(
        f"/admin/support-ticket/messages/{ticket_id}",
        headers={**headers, "Accept": "application/json"},
    )
    assert live.status_code == 200, live.text
    payload = live.json()
    assert payload["ticket_id"] == ticket_id
    assert payload["status"] == "open"
    bodies = [m["body"] for m in payload["messages"]]
    assert "Need help from ops" in bodies
    assert "Chat compose reply from ops" in bodies
    assert all("id" in m and "author_key" in m for m in payload["messages"])
    # Poll payload is data, not HTML — bodies stay plain text.
    assert "<script>" not in live.text


def test_place_admin_is_registered_and_gated() -> None:
    from tourism_backend.modules.admin.presentation.views import PlaceAdmin
    from tourism_backend.modules.places.infrastructure.models import Place

    class _FakeAdmin:
        def __init__(self) -> None:
            self.views: list[object] = []

        def add_view(self, view: object) -> None:
            self.views.append(view)

    admin = _FakeAdmin()
    register_views(admin, Settings(app_env="test"))
    assert any(getattr(v, "model", None) is Place for v in admin.views)

    # Places arrive from the import pipeline; deleting one would orphan route
    # stops, so archiving via status is the only removal path.
    assert PlaceAdmin.can_create is False
    assert PlaceAdmin.can_delete is False
    assert PlaceAdmin.can_edit is True

    # publication_status must never be hand-editable: it is only reachable
    # through the audited actions, which is what makes the gate a gate.
    assert Place.publication_status not in PlaceAdmin.form_columns
    assert PlaceAdmin.publish_places._action is True
    assert PlaceAdmin.reject_places._action is True
    assert PlaceAdmin.unpublish_places._action is True


def test_place_publication_gate_fails_closed() -> None:
    """A place the gate cannot evaluate must not slip through as publishable."""
    from tourism_backend.modules.places.application.publication_readiness import (
        PlacePublicationFacts,
        is_ready_for_publication,
    )

    incomplete = PlacePublicationFacts(
        name="Без описания",
        has_locality=True,
        category_count=1,
        short_description=None,
        description=None,
        content_enrichment_status="missing",
        has_cover_photo=True,
        temporary_closure_status=None,
    )
    assert is_ready_for_publication(incomplete) is False


async def test_runtime_config_ai_provider_save_persists_and_audits(
    admin_client: AsyncClient,
) -> None:
    """Workstream E: the admin AI-provider switch actually writes through to
    the runtime_settings table the chat reads at request time, and leaves an
    audit trail — not just a form that appears to save."""
    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text

    show = await admin_client.get("/admin/config/ai-provider", headers=headers)
    assert show.status_code == 200, show.text
    assert "AI-провайдер" in show.text

    save = await admin_client.post(
        "/admin/config/ai-provider/save",
        data={"ai_provider": "gemini"},
        headers=headers,
        follow_redirects=False,
    )
    assert save.status_code == 303, save.text

    after = await admin_client.get("/admin/config/ai-provider", headers=headers)
    assert after.status_code == 200, after.text
    assert "переопределено в админке" in after.text

    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    async with engine.connect() as conn:
        row = (
            await conn.execute(text("SELECT value FROM runtime_settings WHERE key = 'ai_provider'"))
        ).one()
        assert row.value == "gemini"
        audit_row = (
            await conn.execute(
                text(
                    "SELECT action, metadata_json FROM admin_audit_events "
                    "WHERE entity_type = 'runtime_setting' AND entity_id = 'ai_provider' "
                    "ORDER BY created_at DESC LIMIT 1"
                )
            )
        ).one()
        assert audit_row.action == "runtime_config.ai_provider.update"
    await engine.dispose()

    # Reject an unlisted/unknown provider outright — never write garbage.
    rejected = await admin_client.post(
        "/admin/config/ai-provider/save",
        data={"ai_provider": "not-a-real-provider"},
        headers=headers,
        follow_redirects=False,
    )
    assert rejected.status_code == 303, rejected.text
    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    async with engine.connect() as conn:
        row = (
            await conn.execute(text("SELECT value FROM runtime_settings WHERE key = 'ai_provider'"))
        ).one()
        assert row.value == "gemini"  # unchanged from the earlier valid save
    await engine.dispose()


async def test_runtime_config_requires_admin_role_not_just_login(
    admin_client: AsyncClient,
) -> None:
    """An operator with only the "ops" role must not be able to reach or
    change the AI-provider switch — breaking it takes down chat for everyone."""
    ops_login = "ops-only-test"
    ops_password = "ops-only-password-ok"
    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    async with engine.connect() as conn:
        existing = (
            await conn.execute(
                text("SELECT id FROM admin_principals WHERE login = :login"),
                {"login": ops_login},
            )
        ).first()
        if existing is None:
            principal_id = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO admin_principals "
                    "(id, login, password_hash, is_active, created_at, updated_at) "
                    "VALUES (:id, :login, :hash, true, now(), now())"
                ),
                {"id": principal_id, "login": ops_login, "hash": hash_password(ops_password)},
            )
            await conn.execute(
                text(
                    "INSERT INTO admin_role_bindings (id, principal_id, role, created_at) "
                    "VALUES (:id, :principal_id, 'ops', now())"
                ),
                {"id": uuid4(), "principal_id": principal_id},
            )
            await conn.commit()
    await engine.dispose()

    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": ops_login, "password": ops_password},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text

    show = await admin_client.get(
        "/admin/config/ai-provider", headers=headers, follow_redirects=False
    )
    assert show.status_code == 403, show.text

    save = await admin_client.post(
        "/admin/config/ai-provider/save",
        data={"ai_provider": "mock"},
        headers=headers,
        follow_redirects=False,
    )
    assert save.status_code == 403, save.text


def test_article_admin_views_are_registered_and_write_gated() -> None:
    """Articles reach ops read-only apart from the moderator note.

    Status must not be hand-editable: publishing goes through
    article_service.set_article_status, which is what stamps published_at
    and sends the author their notification. Editing the column directly
    would skip both.
    """
    from tourism_backend.modules.admin.presentation.views import (
        ArticleAdmin,
        ArticleBlockAdmin,
        ArticleCommentAdmin,
    )
    from tourism_backend.modules.content.infrastructure.models import (
        Article,
        ArticleBlock,
        ArticleComment,
    )

    class _FakeAdmin:
        def __init__(self) -> None:
            self.views: list[object] = []

        def add_view(self, view: object) -> None:
            self.views.append(view)

    admin = _FakeAdmin()
    register_views(admin, Settings(app_env="test"))
    models = {getattr(v, "model", None) for v in admin.views}
    assert {Article, ArticleBlock, ArticleComment} <= models

    for view in (ArticleAdmin, ArticleBlockAdmin, ArticleCommentAdmin):
        assert view.can_create is False
        assert view.can_delete is False

    assert Article.status not in ArticleAdmin.form_columns
    assert ArticleAdmin.form_columns == [Article.moderator_note, Article.is_featured]
    assert ArticleComment.status not in ArticleCommentAdmin.form_columns

    # Blocks are rebuilt as a set whenever the author edits the article, so
    # an ops edit here would be silently overwritten.
    assert ArticleBlockAdmin.can_edit is False

    # ...but read-only must not mean "no way to moderate": with status out of
    # form_columns and no actions, the admin had no publish control at all and
    # a pending article could never go live (reported 2026-09-03).
    for handler in (ArticleAdmin.publish_articles, ArticleAdmin.reject_articles):
        assert getattr(handler, "_action", False) is True
        assert handler._add_in_list is True
    assert ArticleBlock.media_attachment_id in ArticleBlockAdmin.column_list


def test_help_admin_requires_support_permission_and_never_edits_article_text() -> None:
    """Publication belongs in the admin; rewriting the text does not.

    Search matches embeddings on the article's `content_hash`, and the
    importer refuses a changed body under the same revision — an edit form
    here would desync both without saying so.
    """
    from starlette.requests import Request

    from tourism_backend.modules.admin.presentation.views import (
        SupportHelpIndexAdmin,
        SupportHelpRevisionAdmin,
    )
    from tourism_backend.modules.support.infrastructure.help_models import (
        SupportHelpRevision,
    )

    assert SupportHelpRevisionAdmin.can_edit is False
    assert SupportHelpRevisionAdmin.can_create is False
    assert SupportHelpRevisionAdmin.can_delete is False

    listed = list(SupportHelpRevisionAdmin.column_list)
    for column in (
        SupportHelpRevision.status,
        SupportHelpRevision.review_until,
        SupportHelpRevision.published_at,
        SupportHelpRevision.approved_by,
    ):
        assert column in listed
    assert SupportHelpRevision.status in SupportHelpRevisionAdmin.column_formatters
    assert SupportHelpRevision.review_until in SupportHelpRevisionAdmin.column_formatters

    def _request(permissions: set[str]) -> Request:
        scope = {"type": "http", "session": {}}
        request = Request(scope)  # type: ignore[arg-type]
        request.state.admin_permissions = frozenset(permissions)
        return request

    for view in (SupportHelpRevisionAdmin, SupportHelpIndexAdmin):
        instance = view()
        assert instance.is_accessible(_request({"support.read"})) is True
        assert instance.is_accessible(_request(set())) is False
        assert instance.is_visible(_request(set())) is False


def test_help_views_are_registered_and_their_template_exists() -> None:
    from pathlib import Path

    from jinja2 import Environment, FileSystemLoader

    from tourism_backend.modules.admin.presentation.views import (
        SupportHelpIndexAdmin,
        SupportHelpRevisionAdmin,
    )
    from tourism_backend.modules.support.infrastructure.help_models import (
        SupportHelpRevision,
    )

    class _FakeAdmin:
        def __init__(self) -> None:
            self.views: list[object] = []

        def add_view(self, view: object) -> None:
            self.views.append(view)

    admin = _FakeAdmin()
    register_views(admin, Settings(app_env="test"))
    assert any(getattr(v, "model", None) is SupportHelpRevision for v in admin.views)
    assert any(v is SupportHelpIndexAdmin for v in admin.views)
    assert SupportHelpRevisionAdmin in admin.views

    # The page is only exercised at runtime, so a syntax error would ship.
    templates = (
        Path(__file__).resolve().parents[2] / "src/tourism_backend/modules/admin/theme/templates"
    )
    env = Environment(loader=FileSystemLoader(str(templates)), autoescape=True)
    env.parse((templates / "sqladmin/support_help_index.html").read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_editors_set_days_and_car_parks_of_a_route(admin_client: AsyncClient) -> None:
    """Spec 14a/14b: the admin page stores day breaks and car parks by place."""
    headers = {"Origin": "http://test"}
    phone = f"+7910{uuid4().int % 10_000_000:07d}"
    await admin_client.post(
        "/api/v1/auth/otp/request", json={"display_name": "Автор", "phone": phone}
    )
    verified = await admin_client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    user_headers = {"Authorization": f"Bearer {verified.json()['access_token']}"}
    places = await admin_client.get("/api/v1/places", params={"region_slug": "crimea", "limit": 3})
    place_ids = [item["id"] for item in places.json()["items"][:3]]
    saved = await admin_client.post(
        "/api/v1/routes/drafts",
        headers=user_headers,
        json={"name": "Для редакции", "place_ids": place_ids, "filters": ["На машине"]},
    )
    route_id = saved.json()["id"]

    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text
    page = await admin_client.get(f"/admin/route-structure?route_id={route_id}", headers=headers)
    assert page.status_code == 200, page.text
    assert "Для редакции" in page.text

    bad = await admin_client.post(
        f"/admin/route-structure?route_id={route_id}",
        data={f"parking_{place_ids[1]}": "не координаты"},
        headers=headers,
        follow_redirects=False,
    )
    assert bad.status_code == 303
    saved_form = await admin_client.post(
        f"/admin/route-structure?route_id={route_id}",
        data={f"break_{place_ids[0]}": "on", f"parking_{place_ids[1]}": "44.742, 33.92"},
        headers=headers,
        follow_redirects=False,
    )
    assert saved_form.status_code == 303, saved_form.text

    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT day_breaks, parking_overrides, days_manual "
                        "FROM routes WHERE id = :id"
                    ),
                    {"id": route_id},
                )
            ).one()
            days = await conn.scalar(
                text("SELECT count(*) FROM route_days WHERE route_id = :id"), {"id": route_id}
            )
            audit = await conn.scalar(
                text(
                    "SELECT count(*) FROM admin_audit_events "
                    "WHERE action = 'route.structure.update' AND entity_id = :id"
                ),
                {"id": route_id},
            )
        assert row.day_breaks == [place_ids[0]]
        assert row.parking_overrides == {place_ids[1]: [33.92, 44.742]}
        assert row.days_manual is True
        assert days == 2
        assert audit == 1

        # A ticket price on a cable car leg (spec 33, D14) is entered on the
        # same page and survives the rebuild the save runs.
        async with engine.begin() as conn:
            segment_id = await conn.scalar(
                text(
                    "UPDATE route_segments SET mode = 'cable_car', origin = 'editor' "
                    "WHERE id = (SELECT id FROM route_segments WHERE route_id = :id "
                    "ORDER BY leg_index, seq LIMIT 1) RETURNING id"
                ),
                {"id": route_id},
            )
        page = await admin_client.get(
            f"/admin/route-structure?route_id={route_id}", headers=headers
        )
        assert f"price_{segment_id}" in page.text
        priced = await admin_client.post(
            f"/admin/route-structure?route_id={route_id}",
            data={f"break_{place_ids[0]}": "on", f"price_{segment_id}": "900"},
            headers=headers,
            follow_redirects=False,
        )
        assert priced.status_code == 303, priced.text
        async with engine.connect() as conn:
            prices = (
                await conn.execute(
                    text(
                        "SELECT mode, price_amount FROM route_segments "
                        "WHERE route_id = :id AND price_amount IS NOT NULL"
                    ),
                    {"id": route_id},
                )
            ).all()
        assert [(row.mode, row.price_amount) for row in prices] == [("cable_car", 900)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_editors_suspend_lines_and_keep_timetables(admin_client: AsyncClient) -> None:
    """Spec 12b, section 2: line status and timetable periods from the admin."""
    headers = {"Origin": "http://test"}
    line_id = uuid4()
    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transit_lines (id, osm_id, kind, ref, name, status, "
                    "needs_mapping, created_at, updated_at) VALUES (:id, :osm, 'trolleybus', "
                    "'51', 'Троллейбус для теста', 'active', false, now(), now())"
                ),
                {"id": line_id, "osm": f"manual-{line_id.hex[:20]}"},
            )
        login = await admin_client.post(
            "/admin/login",
            data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
            headers=headers,
            follow_redirects=False,
        )
        assert login.status_code in {302, 303}, login.text
        listing = await admin_client.get("/admin/transit?q=для теста", headers=headers)
        assert listing.status_code == 200, listing.text
        assert "Троллейбус для теста" in listing.text
        # The menu opens the list; the line page has no entry of its own.
        assert '/admin/transit"' in listing.text
        assert "Линия транспорта" not in listing.text
        page = f"/admin/transit/line?id={line_id}"

        no_reason = await admin_client.post(
            page,
            data={"action": "line", "status": "suspended"},
            headers=headers,
            follow_redirects=False,
        )
        assert no_reason.status_code == 303
        suspended = await admin_client.post(
            page,
            data={
                "action": "line",
                "status": "suspended",
                "suspend_reason": "Ремонт",
                "speed_kmh": "18",
            },
            headers=headers,
            follow_redirects=False,
        )
        assert suspended.status_code == 303
        bad_period = await admin_client.post(
            page,
            data={"action": "schedule", "title": "Будни", "day_0": "on"},
            headers=headers,
            follow_redirects=False,
        )
        assert bad_period.status_code == 303
        period = await admin_client.post(
            page,
            data={
                "action": "schedule",
                "title": "Будни",
                "day_0": "on",
                "day_1": "on",
                "headway_minutes": "20",
                "first_departure": "06:00",
                "last_departure": "22:00",
                "source": "звонок перевозчику",
                "checked_at": "2026-09-01",
            },
            headers=headers,
            follow_redirects=False,
        )
        assert period.status_code == 303
        shown = await admin_client.get(page, headers=headers)
        assert shown.status_code == 200, shown.text
        assert "каждые 20 мин" in shown.text

        async with engine.connect() as conn:
            line = (
                await conn.execute(
                    text(
                        "SELECT status, suspend_reason, speed_kmh FROM transit_lines WHERE id = :id"
                    ),
                    {"id": line_id},
                )
            ).one()
            schedule_id = await conn.scalar(
                text("SELECT id FROM transit_schedules WHERE line_id = :id"), {"id": line_id}
            )
        assert (line.status, line.suspend_reason, line.speed_kmh) == ("suspended", "Ремонт", 18)
        assert schedule_id is not None

        edit = await admin_client.get(f"{page}&edit={schedule_id}", headers=headers)
        assert 'value="20"' in edit.text
        removed = await admin_client.post(
            page,
            data={"action": "delete", "schedule_id": str(schedule_id)},
            headers=headers,
            follow_redirects=False,
        )
        assert removed.status_code == 303
        async with engine.connect() as conn:
            left = await conn.scalar(
                text("SELECT count(*) FROM transit_schedules WHERE line_id = :id"),
                {"id": line_id},
            )
            audit = await conn.scalar(
                text(
                    "SELECT count(*) FROM admin_audit_events WHERE action LIKE 'transit.%' "
                    "AND (entity_id = :line OR entity_id = :schedule)"
                ),
                {"line": str(line_id), "schedule": str(schedule_id)},
            )
        assert left == 0
        assert audit == 3
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM transit_lines WHERE id = :id"), {"id": line_id})
        await engine.dispose()


@pytest.mark.asyncio
async def test_difficulty_feedback_report_renders(admin_client: AsyncClient) -> None:
    """Spec 17, section 7: the admin report of post-run answers opens."""
    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text
    page = await admin_client.get("/admin/difficulty-feedback", headers=headers)
    assert page.status_code == 200, page.text
    assert "Сложность: отзывы после прохождения" in page.text
    # BACKEND-36: places skipped as closed or dangerous, for the editors.
    signals = await admin_client.get("/admin/skip-signals", headers=headers)
    assert signals.status_code == 200, signals.text
    assert "Точки, которые пропускают как закрытые или опасные" in signals.text


@pytest.mark.asyncio
async def test_difficulty_feedback_only_for_own_finished_runs(admin_client: AsyncClient) -> None:
    phone = f"+7914{uuid4().int % 10_000_000:07d}"
    await admin_client.post(
        "/api/v1/auth/otp/request", json={"display_name": "Путник", "phone": phone}
    )
    verified = await admin_client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    headers = {"Authorization": f"Bearer {verified.json()['access_token']}"}
    missing = await admin_client.post(
        f"/api/v1/route-executions/{uuid4()}/difficulty-feedback",
        json={"answer": "harder"},
        headers=headers,
    )
    assert missing.status_code == 404
    wrong = await admin_client.post(
        f"/api/v1/route-executions/{uuid4()}/difficulty-feedback",
        json={"answer": "too hard"},
        headers=headers,
    )
    assert wrong.status_code == 422


@pytest.mark.asyncio
async def test_moderator_compares_and_approves_an_edit_of_a_published_route(
    admin_client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec 15 D5, D6: approving an edit replaces the published route's
    content under the same id; the edit row itself is never published."""
    from tourism_backend.modules.routes.application import media as route_media

    monkeypatch.setattr(route_media, "_MEDIA_ROOT", tmp_path)
    headers = {"Origin": "http://test"}
    phone = f"+7913{uuid4().int % 10_000_000:07d}"
    await admin_client.post(
        "/api/v1/auth/otp/request", json={"display_name": "Автор", "phone": phone}
    )
    verified = await admin_client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    user_headers = {"Authorization": f"Bearer {verified.json()['access_token']}"}
    places = await admin_client.get("/api/v1/places", params={"region_slug": "crimea", "limit": 3})
    place_ids = [item["id"] for item in places.json()["items"][:3]]
    saved = await admin_client.post(
        "/api/v1/routes/drafts",
        headers=user_headers,
        json={"name": "Версия первая", "place_ids": place_ids[:2], "filters": []},
    )
    route_id = saved.json()["id"]
    buffer = io.BytesIO()
    Image.new("RGB", (48, 32), color=(35, 90, 55)).save(buffer, format="PNG")
    upload = await admin_client.post(
        f"/api/v1/routes/drafts/{route_id}/media",
        headers=user_headers,
        data={"position": "0"},
        files={"file": ("route.png", buffer.getvalue(), "image/png")},
    )
    assert upload.status_code == 200, upload.text

    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE routes SET publication_status = 'published', visibility = 'public', "
                    "lifecycle_status = 'active' WHERE id = :id"
                ),
                {"id": route_id},
            )
        edited = await admin_client.post(
            "/api/v1/routes/drafts",
            headers=user_headers,
            json={
                "route_id": route_id,
                "name": "Версия вторая",
                "place_ids": place_ids,
                "filters": [],
            },
        )
        assert edited.json()["revision_status"] == "draft"
        submitted = await admin_client.post(
            f"/api/v1/routes/{route_id}/submit", headers=user_headers
        )
        assert submitted.json()["revision_status"] == "pending_review"
        async with engine.connect() as conn:
            revision_id = await conn.scalar(
                text(
                    "SELECT id FROM routes WHERE revision_of_route_id = :id "
                    "AND publication_status = 'pending_review'"
                ),
                {"id": route_id},
            )
        assert revision_id is not None

        login = await admin_client.post(
            "/admin/login",
            data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
            headers=headers,
            follow_redirects=False,
        )
        assert login.status_code in {302, 303}, login.text
        page = await admin_client.get(
            f"/admin/route-revision?route_id={revision_id}", headers=headers
        )
        assert page.status_code == 200, page.text
        assert "Версия первая" in page.text
        assert "Версия вторая" in page.text
        # A route that is not an edit has nothing to compare.
        plain = await admin_client.get(
            f"/admin/route-revision?route_id={route_id}", headers=headers
        )
        assert plain.status_code == 200
        assert "Правка не найдена" in plain.text
        listing = await admin_client.get("/admin/route/list", headers=headers)
        assert listing.status_code == 200, listing.text
        assert "Сравнить версии" in listing.text

        # A user's route is not approved without «горный или нет» (BACKEND-39).
        refused = await admin_client.get(
            f"/admin/route/action/approve-routes?pks={revision_id}",
            headers=headers,
            follow_redirects=False,
        )
        assert refused.status_code in {302, 303}, refused.text
        async with engine.connect() as conn:
            still = await conn.scalar(
                text("SELECT publication_status FROM routes WHERE id = :id"),
                {"id": revision_id},
            )
        assert still == "pending_review"

        approved = await admin_client.get(
            f"/admin/route/action/approve-routes-flat?pks={revision_id}",
            headers=headers,
            follow_redirects=False,
        )
        assert approved.status_code in {302, 303}, approved.text

        public = await admin_client.get(f"/api/v1/routes/{route_id}")
        assert public.status_code == 200, public.text
        assert public.json()["is_mountain"] is False
        assert public.json()["mountain_source"] == "manual"
        assert public.json()["name"] == "Версия вторая"
        assert len(public.json()["stops"]) == 3
        assert len(public.json()["media"]) == 1
        assert (await admin_client.get(f"/api/v1/routes/{revision_id}")).status_code == 404
        async with engine.connect() as conn:
            revision_status = await conn.scalar(
                text("SELECT publication_status FROM routes WHERE id = :id"),
                {"id": revision_id},
            )
            audit = await conn.scalar(
                text(
                    "SELECT count(*) FROM admin_audit_events "
                    "WHERE action = 'admin.route_revision_published' AND entity_id = :id"
                ),
                {"id": route_id},
            )
            notified = await conn.scalar(
                text(
                    "SELECT title FROM notifications WHERE target_id = :id "
                    "AND kind = 'route_published' ORDER BY created_at DESC LIMIT 1"
                ),
                {"id": route_id},
            )
        assert revision_status == "deleted"
        assert audit == 1
        assert notified == "Правка маршрута опубликована"
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM media_attachments WHERE entity_type = 'route' AND entity_id IN "
                    "(SELECT id FROM routes WHERE id = :id OR revision_of_route_id = :id)"
                ),
                {"id": route_id},
            )
            await conn.execute(text("DELETE FROM routes WHERE id = :id"), {"id": route_id})
        await engine.dispose()


async def test_place_price_save_marks_editor_and_counts_for_routes(
    admin_client: AsyncClient,
) -> None:
    """BACKEND-55: the editors' price page writes a checked price, refuses a
    wrong one, and the route queue sees it."""
    from tourism_backend.modules.places.application.pricing import price_queue
    from tourism_backend.modules.places.infrastructure.models import Place
    from tourism_backend.modules.routes.infrastructure.models import Route, RouteStop

    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text

    app = admin_client._transport.app  # type: ignore[attr-defined]
    async with app.state.session_factory() as session:
        place_id = await session.scalar(
            select(RouteStop.place_id)
            .join(Route, Route.id == RouteStop.route_id)
            .where(Route.publication_status == "published", RouteStop.is_optional.is_(False))
            .limit(1)
        )
        if place_id is None:
            pytest.skip("no published route in the test database")
        place = await session.get(Place, place_id)
        assert place is not None
        saved_state = {
            key: getattr(place, key)
            for key in (
                "payment_status",
                "is_paid",
                "price_min_amount",
                "price_max_amount",
                "price_notes",
                "price_currency",
                "price_source",
                "price_checked_at",
            )
        }

    try:
        page = await admin_client.get("/admin/place-prices?show=all", headers=headers)
        assert page.status_code == 200, page.text
        assert "Цены мест" in page.text

        wrong = await admin_client.post(
            "/admin/place-prices/save",
            data={"place_id": str(place_id), "payment_status": "free", "min_amount": "300"},
            headers=headers,
            follow_redirects=False,
        )
        assert wrong.status_code == 303
        async with app.state.session_factory() as session:
            unchanged = await session.get(Place, place_id)
            assert unchanged is not None
            assert unchanged.price_min_amount == saved_state["price_min_amount"]

        ok = await admin_client.post(
            "/admin/place-prices/save",
            data={
                "place_id": str(place_id),
                "payment_status": "paid",
                "min_amount": "450",
                "max_amount": "700",
                "notes": "льготы детям",
            },
            headers=headers,
            follow_redirects=False,
        )
        assert ok.status_code == 303, ok.text
        async with app.state.session_factory() as session:
            place = await session.get(Place, place_id)
            assert place is not None
            assert (place.payment_status, place.price_min_amount, place.price_max_amount) == (
                "paid",
                450,
                700,
            )
            assert place.price_source == "editor"
            assert place.price_checked_at is not None
            audit = await session.scalar(
                select(AdminAuditEvent)
                .where(
                    AdminAuditEvent.action == "admin.place_price",
                    AdminAuditEvent.entity_id == str(place_id),
                )
                .order_by(AdminAuditEvent.created_at.desc())
                .limit(1)
            )
            assert audit is not None
            queue = await price_queue(session, now=datetime.now(UTC), show="all")
            row = next(r for r in queue.rows if r.place_id == place_id)
            assert row.counts is True
            todo = await price_queue(session, now=datetime.now(UTC))
            assert all(r.place_id != place_id for r in todo.rows)
            # BACKEND-56: the routes through the place were recounted at once.
            costs = list(
                await session.scalars(
                    select(Route.cost).where(
                        Route.id.in_(
                            select(RouteStop.route_id).where(RouteStop.place_id == place_id)
                        )
                    )
                )
            )
            assert costs
            assert all(c is not None for c in costs)
            assert all(c["tickets"]["max"] >= 700 for c in costs)
    finally:
        async with app.state.session_factory() as session:
            place = await session.get(Place, place_id)
            assert place is not None
            for key, value in saved_state.items():
                setattr(place, key, value)
            await session.commit()


async def test_route_cost_rules_save_validates_and_recounts(admin_client: AsyncClient) -> None:
    """BACKEND-56: the cost rules page refuses a bad value and recounts routes."""
    from tourism_backend.modules.routes.infrastructure.models import Route
    from tourism_backend.modules.runtime_config.infrastructure.models import RuntimeSetting

    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text
    page = await admin_client.get("/admin/config/route-cost", headers=headers)
    assert page.status_code == 200, page.text
    assert "Стоимость маршрутов" in page.text

    app = admin_client._transport.app  # type: ignore[attr-defined]
    try:
        bad = await admin_client.post(
            "/admin/config/route-cost/save",
            data={"rt_cost_level_bounds": "5000,1000,9000"},
            headers=headers,
            follow_redirects=False,
        )
        assert bad.status_code == 303
        async with app.state.session_factory() as session:
            assert await session.get(RuntimeSetting, "rt_cost_level_bounds") is None

        ok = await admin_client.post(
            "/admin/config/route-cost/save",
            data={"rt_cost_level_bounds": "1000,3000,9000", "rt_cost_bus_fare": "70"},
            headers=headers,
            follow_redirects=False,
        )
        assert ok.status_code == 303, ok.text
        async with app.state.session_factory() as session:
            stored = await session.get(RuntimeSetting, "rt_cost_level_bounds")
            assert stored is not None
            assert stored.value == "1000,3000,9000"
            costs = list(
                await session.scalars(
                    select(Route.cost).where(Route.publication_status == "published")
                )
            )
            assert costs
            assert all(c is not None for c in costs)
            assert all(c["level_bounds"] == [1000, 3000, 9000] for c in costs)
    finally:
        async with app.state.session_factory() as session:
            for key in ("rt_cost_level_bounds", "rt_cost_bus_fare"):
                row = await session.get(RuntimeSetting, key)
                if row is not None:
                    await session.delete(row)
            await session.commit()


@pytest.mark.asyncio
async def test_app_errors_page_lists_what_the_app_reported(admin_client: AsyncClient) -> None:
    """BACKEND-73: the page shows a report under its own permission."""
    from datetime import UTC, datetime

    from tourism_backend.modules.admin.application.permissions import PERMISSION_LABELS
    from tourism_backend.modules.app_stats.infrastructure.models import AppErrorReport
    from tourism_backend.modules.identity.infrastructure.models import User

    assert "app_errors.read" in PERMISSION_LABELS
    headers = {"Origin": "http://test"}
    login = await admin_client.post(
        "/admin/login",
        data={"username": _ADMIN_LOGIN, "password": _ADMIN_PASSWORD},
        headers=headers,
        follow_redirects=False,
    )
    assert login.status_code in {302, 303}, login.text
    phone = f"+7906{uuid4().int % 10_000_000:07d}"
    await admin_client.post(
        "/api/v1/auth/otp/request", json={"display_name": "Тестер", "phone": phone}
    )
    app = admin_client._transport.app  # type: ignore[attr-defined]
    async with app.state.session_factory() as session:
        user_id = await session.scalar(select(User.id).limit(1))
        if user_id is None:
            verified = await admin_client.post(
                "/api/v1/auth/otp/verify",
                json={
                    "phone": phone,
                    "code": "1234",
                    "privacy_accepted": True,
                    "personal_data_accepted": True,
                },
            )
            assert verified.status_code == 200, verified.text
            user_id = await session.scalar(select(User.id).limit(1))
        assert user_id is not None
        now = datetime.now(UTC)
        report = AppErrorReport(
            user_id=user_id,
            kind="blank_screen",
            error_type="RouteScreenNotShown",
            screen="/routes/:id",
            app_version="0.3.6",
            build_number=34,
            platform="android",
            occurred_at=now,
            created_at=now,
        )
        session.add(report)
        await session.commit()
    try:
        page = await admin_client.get("/admin/app-errors?kind=blank_screen", headers=headers)
        assert page.status_code == 200, page.text
        assert "RouteScreenNotShown" in page.text
        assert "Пустой экран" in page.text
    finally:
        async with app.state.session_factory() as session:
            await session.delete(await session.get(AppErrorReport, report.id))
            await session.commit()
