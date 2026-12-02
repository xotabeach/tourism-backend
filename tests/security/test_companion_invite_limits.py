"""Real send budget survives declines, revocation and inbox deletion (BACKEND-78)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from tourism_backend.config import Settings
from tourism_backend.main import create_app
from tourism_backend.modules.companions.application import groups
from tourism_backend.modules.companions.infrastructure.models import (
    CompanionInviteSend,
    CompanionMember,
)
from tourism_backend.modules.notifications.application import service as notifications
from tourism_backend.modules.notifications.infrastructure.models import Notification

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql+asyncpg://tourism:local-tourism-password@localhost:5433/tourism"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6380/0")


@pytest.fixture
async def invite_app(monkeypatch) -> AsyncIterator[FastAPI]:
    async def no_external_push(*_args, **_kwargs):
        return None

    monkeypatch.setattr(notifications, "maybe_push_notification", no_external_push)
    app = create_app(
        Settings(
            app_env="test",
            database_url=DATABASE_URL,
            database_url_sync=DATABASE_URL.replace("+asyncpg", "+psycopg"),
            redis_url=REDIS_URL,
            auth_otp_accept_any=True,
            jwt_signing_key="test-jwt-signing-key-at-least-32-chars!!",
        )
    )
    try:
        yield app
    finally:
        await app.state.redis.aclose()
        await app.state.engine.dispose()


@pytest.fixture
async def client(invite_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=invite_app), base_url="http://test") as http:
        yield http


async def user(client: AsyncClient) -> tuple[str, dict[str, str]]:
    phone = f"+7907{uuid4().int % 10_000_000:07d}"
    req = await client.post(
        "/api/v1/auth/otp/request", json={"phone": phone, "display_name": "Invite probe"}
    )
    assert req.status_code == 204, req.text
    login = await client.post(
        "/api/v1/auth/otp/verify",
        json={
            "phone": phone,
            "code": "1234",
            "privacy_accepted": True,
            "personal_data_accepted": True,
        },
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    me = await client.get("/api/v1/me", headers=headers)
    assert me.status_code == 200
    return me.json()["id"], headers


async def friends(client: AsyncClient, a, b) -> None:
    a_id, a_headers = a
    b_id, b_headers = b
    for headers, target in [(a_headers, b_id), (b_headers, a_id)]:
        response = await client.put("/api/v1/users/" + target + "/like", headers=headers)
        assert response.status_code == 204, response.text


async def pair_and_group(client: AsyncClient):
    actor = await user(client)
    target = await user(client)
    await friends(client, actor, target)
    listed = await client.get("/api/v1/routes", params={"limit": 1})
    assert listed.status_code == 200
    assert listed.json()["items"], "Seed public routes required"
    created = await client.post(
        "/api/v1/companion-groups",
        headers=actor[1],
        json={"route_id": listed.json()["items"][0]["id"]},
    )
    assert created.status_code == 201, created.text
    return actor, target, "/api/v1/companion-groups/" + created.json()["id"]


async def send(client, actor, target, url):
    return await client.post(url + "/invites", headers=actor[1], json={"user_id": target[0]})


async def count_sends(app: FastAPI, actor_id: str) -> int:
    async with app.state.session_factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(CompanionInviteSend)
                .where(CompanionInviteSend.actor_user_id == UUID(actor_id))
            )
            or 0
        )


@pytest.mark.asyncio
async def test_decline_cannot_be_reset_by_organizer_remove(client, invite_app):
    actor, target, url = await pair_and_group(client)
    assert (await send(client, actor, target, url)).status_code == 200
    declined = await client.post(url + "/decline", headers=target[1])
    assert declined.status_code == 200
    removed = await client.delete(url + "/members/" + target[0], headers=actor[1])
    assert removed.status_code == 200
    again = await send(client, actor, target, url)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "companion_invite_declined"
    async with invite_app.state.session_factory() as session:
        row = await session.scalar(
            select(CompanionMember).where(
                CompanionMember.group_id == UUID(url.rsplit("/", 1)[1]),
                CompanionMember.user_id == UUID(target[0]),
            )
        )
        assert row.state == "declined"
    assert await count_sends(invite_app, actor[0]) == 1


@pytest.mark.asyncio
async def test_reinvite_budget_survives_member_mutation_and_inbox_deletion(client, invite_app):
    actor, target, url = await pair_and_group(client)
    for iteration in range(groups.DAILY_INVITE_LIMIT):
        sent = await send(client, actor, target, url)
        assert sent.status_code == 200, sent.text
        # Retrying a live invitation must not charge budget or notify again.
        replay = await send(client, actor, target, url)
        assert replay.status_code == 200, replay.text
        removed = await client.delete(url + "/members/" + target[0], headers=actor[1])
        assert removed.status_code == 200
        # Erase the inbox: send history must still belong to the organizer.
        async with invite_app.state.session_factory() as session:
            await session.execute(
                delete(Notification).where(Notification.user_id == UUID(target[0]))
            )
            if iteration % 2 == 0:
                await session.execute(
                    delete(CompanionMember).where(
                        CompanionMember.group_id == UUID(url.rsplit("/", 1)[1]),
                        CompanionMember.user_id == UUID(target[0]),
                    )
                )
            await session.commit()
    blocked = await send(client, actor, target, url)
    assert blocked.status_code == 429, blocked.text
    assert blocked.json()["error"]["code"] == "rate_limited"
    assert await count_sends(invite_app, actor[0]) == groups.DAILY_INVITE_LIMIT


@pytest.mark.asyncio
async def test_rejected_invites_do_not_consume_budget(client, invite_app):
    actor, target, url = await pair_and_group(client)
    stranger = await user(client)
    not_mutual = await send(client, actor, stranger, url)
    assert not_mutual.status_code == 409
    assert await count_sends(invite_app, actor[0]) == 0
    assert (await send(client, actor, target, url)).status_code == 200
    # Repeated active invite is idempotent and consumes no second unit.
    assert (await send(client, actor, target, url)).status_code == 200
    assert await count_sends(invite_app, actor[0]) == 1


@pytest.mark.asyncio
async def test_rolling_window_excludes_old_sends_and_keeps_recent_sends(
    client, invite_app, monkeypatch
):
    actor, target, url = await pair_and_group(client)
    now = datetime.now(UTC)
    monkeypatch.setattr(groups, "_now", lambda: now)
    async with invite_app.state.session_factory() as session:
        for _ in range(groups.DAILY_INVITE_LIMIT):
            session.add(
                CompanionInviteSend(
                    actor_user_id=UUID(actor[0]), sent_at=now - timedelta(days=1, seconds=1)
                )
            )
        for _ in range(groups.DAILY_INVITE_LIMIT - 1):
            session.add(
                CompanionInviteSend(actor_user_id=UUID(actor[0]), sent_at=now - timedelta(hours=23))
            )
        await session.commit()
    assert (await send(client, actor, target, url)).status_code == 200
    assert (await client.delete(url + "/members/" + target[0], headers=actor[1])).status_code == 200
    assert (await send(client, actor, target, url)).status_code == 429


@pytest.mark.asyncio
async def test_concurrent_last_budget_slot_is_admitted_once(client, invite_app, monkeypatch):
    actor, target, url = await pair_and_group(client)
    second = await user(client)
    await friends(client, actor, second)
    async with invite_app.state.session_factory() as session:
        for _ in range(groups.DAILY_INVITE_LIMIT - 1):
            session.add(
                CompanionInviteSend(actor_user_id=UUID(actor[0]), sent_at=datetime.now(UTC))
            )
        await session.commit()
    first_inside = asyncio.Event()
    release = asyncio.Event()
    original = groups._ensure_seat
    calls = 0

    async def hold_first(session, group):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_inside.set()
            await release.wait()
        await original(session, group)

    monkeypatch.setattr(groups, "_ensure_seat", hold_first)
    first = asyncio.create_task(send(client, actor, target, url))
    await asyncio.wait_for(first_inside.wait(), 3)
    next_send = asyncio.create_task(send(client, actor, second, url))
    try:
        # The second request cannot enter the send path while the first holds
        # the actor lock; no timing-only race assertion.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(next_send), 0.15)
    finally:
        release.set()
    responses = await asyncio.gather(first, next_send)
    assert sorted(response.status_code for response in responses) == [200, 429]
    assert await count_sends(invite_app, actor[0]) == groups.DAILY_INVITE_LIMIT


@pytest.mark.asyncio
async def test_removal_preserves_all_terminal_states(client, invite_app):
    actor, target, url = await pair_and_group(client)
    assert (await send(client, actor, target, url)).status_code == 200
    for state in ["declined", "revoked", "rejected", "removed", "left"]:
        async with invite_app.state.session_factory() as session:
            member = await session.scalar(
                select(CompanionMember).where(
                    CompanionMember.group_id == UUID(url.rsplit("/", 1)[1]),
                    CompanionMember.user_id == UUID(target[0]),
                )
            )
            member.state = state
            await session.commit()
        assert (
            await client.delete(url + "/members/" + target[0], headers=actor[1])
        ).status_code == 200
        async with invite_app.state.session_factory() as session:
            member = await session.scalar(
                select(CompanionMember).where(
                    CompanionMember.group_id == UUID(url.rsplit("/", 1)[1]),
                    CompanionMember.user_id == UUID(target[0]),
                )
            )
            assert member.state == state
    assert await count_sends(invite_app, actor[0]) == 1


@pytest.mark.asyncio
async def test_organizer_remove_cannot_overwrite_a_concurrent_decline(
    client, invite_app, monkeypatch
):
    from sqlalchemy.ext.asyncio import AsyncSession

    actor, target, url = await pair_and_group(client)
    assert (await send(client, actor, target, url)).status_code == 200
    group_id = UUID(url.rsplit("/", 1)[1])
    inside = asyncio.Event()
    release = asyncio.Event()
    original_commit = AsyncSession.commit

    async def hold_decline(session):
        if any(
            isinstance(row, CompanionMember)
            and row.group_id == group_id
            and row.state == "declined"
            for row in session.dirty
        ):
            await session.flush()
            inside.set()
            await release.wait()
        await original_commit(session)

    monkeypatch.setattr(AsyncSession, "commit", hold_decline)
    decline = asyncio.create_task(client.post(url + "/decline", headers=target[1]))
    await asyncio.wait_for(inside.wait(), 3)
    remove = asyncio.create_task(client.delete(url + "/members/" + target[0], headers=actor[1]))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(remove), 0.15)
    finally:
        release.set()
    responses = await asyncio.gather(decline, remove)
    assert [response.status_code for response in responses] == [200, 200]
    async with invite_app.state.session_factory() as session:
        member = await session.scalar(
            select(CompanionMember).where(
                CompanionMember.group_id == group_id,
                CompanionMember.user_id == UUID(target[0]),
            )
        )
        assert member.state == "declined"
    blocked = await send(client, actor, target, url)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "companion_invite_declined"
