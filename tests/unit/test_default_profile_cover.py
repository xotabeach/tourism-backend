"""Registration and migration must not replace the illustrated default cover."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from tourism_backend.config import Settings
from tourism_backend.modules.identity.application import service
from tourism_backend.modules.identity.application.schemas import OtpVerifyIn, TokenPairOut
from tourism_backend.modules.identity.infrastructure.models import AuthOtpChallenge, User
from tourism_backend.modules.media.application import service as media_service


@pytest.mark.parametrize("existing", [False, True])
async def test_login_never_assigns_catalogue_media(monkeypatch, existing):
    now = datetime.now(UTC)
    user = (
        User(
            id=uuid4(),
            display_name="Путешественник",
            phone_e164="+79001234567",
            privacy_accepted_at=now,
            personal_data_accepted_at=now,
        )
        if existing
        else None
    )
    challenge = AuthOtpChallenge(
        id=uuid4(),
        phone_e164="+79001234567",
        display_name="Путешественник",
        code_digest="test-digest",
        expires_at=now + timedelta(minutes=5),
        attempts=0,
    )
    added = []
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=user),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: challenge)),
        flush=AsyncMock(),
        add=added.append,
    )
    tokens = TokenPairOut(access_token="access", refresh_token="refresh", expires_in=60)
    issue = AsyncMock(return_value=tokens)
    monkeypatch.setattr(service, "_issue_tokens", issue)
    # This catches the previous registration path even with an otherwise empty
    # database: it must not consult or copy reusable catalogue photos at all.
    reusable = AsyncMock(side_effect=AssertionError("Profile defaults are client assets"))
    replace = AsyncMock(side_effect=AssertionError("Must preserve profile media"))
    monkeypatch.setattr(media_service, "list_reusable_covers", reusable)
    monkeypatch.setattr(media_service, "replace_attachment", replace)
    result = await service.verify_otp(
        session,
        SimpleNamespace(),
        Settings(app_env="test", auth_otp_accept_any=True),
        OtpVerifyIn(
            phone="+79001234567",
            code="1234",
            privacy_accepted=True,
            personal_data_accepted=True,
        ),
        client_ip="203.0.113.8",
    )
    assert result is tokens
    reusable.assert_not_awaited()
    replace.assert_not_awaited()
    issued_user = issue.call_args.kwargs["user"]
    assert isinstance(issued_user, User)
    if existing:
        assert issued_user is user
    else:
        assert issued_user in added


def test_migration_archives_only_marked_active_user_covers(monkeypatch):
    path = Path(__file__).parents[2] / "alembic/versions/0105_archive_default_profile_covers.py"
    spec = importlib.util.spec_from_file_location("archive_profile_covers", path)
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.connection.driver_connection.create_function("now", 0, lambda: "upgraded")
        conn.execute(
            text(
                "CREATE TABLE media_attachments (id TEXT PRIMARY KEY, entity_type TEXT, "
                "role TEXT, status TEXT, alt_text TEXT, updated_at TEXT)"
            )
        )
        records = [
            ("default", "user", "cover", "active", "Default profile cover"),
            ("custom", "user", "cover", "active", "My uploaded photo"),
            ("unlabelled", "user", "cover", "active", None),
            ("already_removed", "user", "cover", "archived", "Default profile cover"),
            ("avatar", "user", "avatar", "active", "Default profile cover"),
            ("route", "route", "cover", "active", "Default profile cover"),
            ("place", "place", "cover", "active", "Default profile cover"),
        ]
        conn.execute(
            text("INSERT INTO media_attachments VALUES (:id,:entity,:role,:status,:alt,'before')"),
            [
                dict(zip(("id", "entity", "role", "status", "alt"), row, strict=True))
                for row in records
            ],
        )
        monkeypatch.setattr(
            migration, "op", SimpleNamespace(execute=lambda sql: conn.execute(text(sql)))
        )
        migration.upgrade()
        after = conn.execute(
            text("SELECT id,status,updated_at FROM media_attachments ORDER BY id")
        ).all()
        assert ("default", "archived", "upgraded") in after
        for key, _, _, status, _ in records[1:]:
            assert (key, status, "before") in after
        # A retry cannot touch archived/manual records, and rollback must not
        # resurrect defaults that the owner already removed independently.
        migration.upgrade()
        migration.downgrade()
        assert (
            conn.execute(
                text("SELECT id,status,updated_at FROM media_attachments ORDER BY id")
            ).all()
            == after
        )
    engine.dispose()
