"""SQLAdmin authentication — cookie session, never mobile JWT."""

from __future__ import annotations

import hashlib
import secrets
from contextlib import suppress
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from tourism_backend.config import Settings
from tourism_backend.modules.admin.application.audit import record_audit
from tourism_backend.modules.admin.application.passwords import verify_password
from tourism_backend.modules.admin.application.permissions import effective_permissions
from tourism_backend.modules.admin.infrastructure.models import (
    AdminPermissionOverride,
    AdminPrincipal,
    AdminRoleBinding,
    AdminRolePermission,
)

_SESSION_PRINCIPAL = "admin_principal_id"
_SESSION_ID = "admin_session_id"
ADMIN_SESSION_MAX_AGE = 8 * 60 * 60
_SESSION_ROLES = "admin_roles"
_RATE_WINDOW_SEC = 600
_RATE_LOGIN_LIMIT = 20


def _session_key(session_id: str) -> str:
    return f"admin:session:{session_id}"


def _session_binding(principal: AdminPrincipal) -> str:
    password_version = hashlib.sha256(principal.password_hash.encode()).hexdigest()
    return f"{principal.id}:{password_version}"


class AdminAuthBackend(AuthenticationBackend):
    def __init__(
        self,
        secret_key: str,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        **session_kwargs: Any,
    ) -> None:
        super().__init__(secret_key, **session_kwargs)
        self._session_factory = session_factory
        self._settings = settings

    async def login(self, request: Request) -> bool:
        form = await request.form()
        username = str(form.get("username") or "").strip()
        password = str(form.get("password") or "")
        if not username or not password:
            return False

        redis: Redis | None = getattr(request.app.state, "redis", None)
        client_ip = request.client.host if request.client else "unknown"
        if redis is None:
            return False
        try:
            key = f"admin:login:ip:{client_ip}"
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, _RATE_WINDOW_SEC)
            if count > _RATE_LOGIN_LIMIT:
                return False
        except RedisError:
            return False

        async with self._session_factory() as session:
            result = await session.execute(
                select(AdminPrincipal).where(AdminPrincipal.login == username)
            )
            principal = result.scalar_one_or_none()
            if (
                principal is None
                or not principal.is_active
                or not verify_password(password, principal.password_hash)
            ):
                await record_audit(
                    session,
                    actor_id=None,
                    action="admin.login_failed",
                    entity_type="admin_principal",
                    entity_id=username[:64],
                    ip=client_ip,
                    commit=True,
                )
                return False

            roles_result = await session.execute(
                select(AdminRoleBinding.role).where(AdminRoleBinding.principal_id == principal.id)
            )
            roles = list(roles_result.scalars().all())
            if not roles:
                return False

            session_id = secrets.token_urlsafe(32)
            old_id = request.session.get(_SESSION_ID)
            try:
                if isinstance(old_id, str):
                    await redis.delete(_session_key(old_id))
                if not await redis.set(
                    _session_key(session_id),
                    _session_binding(principal),
                    ex=ADMIN_SESSION_MAX_AGE,
                    nx=True,
                ):
                    return False
            except RedisError:
                return False
            try:
                await record_audit(
                    session,
                    actor_id=principal.id,
                    action="admin.login",
                    entity_type="admin_principal",
                    entity_id=str(principal.id),
                    ip=client_ip,
                    commit=True,
                )
            except Exception:
                # Do not leave a usable server session if login could not be recorded.
                with suppress(RedisError):
                    await redis.delete(_session_key(session_id))
                raise
            request.session.clear()
            request.session[_SESSION_PRINCIPAL] = str(principal.id)
            request.session[_SESSION_ROLES] = roles
            request.session[_SESSION_ID] = session_id
        return True

    async def logout(self, request: Request) -> bool | PlainTextResponse:
        session_id = request.session.get(_SESSION_ID)
        if isinstance(session_id, str):
            redis: Redis | None = getattr(request.app.state, "redis", None)
            try:
                if redis is None:
                    raise RedisError("admin session store unavailable")
                await redis.delete(_session_key(session_id))
            except RedisError:
                return PlainTextResponse("Не удалось завершить сессию. Повторите.", status_code=503)
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        raw_id = request.session.get(_SESSION_PRINCIPAL)
        session_id = request.session.get(_SESSION_ID)
        if not raw_id or not isinstance(session_id, str):
            request.session.clear()
            return False
        redis: Redis | None = getattr(request.app.state, "redis", None)
        try:
            if redis is None:
                return False
            binding = await redis.get(_session_key(session_id))
        except RedisError:
            return False
        if binding is None:
            request.session.clear()
            return False
        try:
            principal_id = UUID(str(raw_id))
        except ValueError:
            request.session.clear()
            return False

        async with self._session_factory() as session:
            principal = await session.get(AdminPrincipal, principal_id)
            if (
                principal is None
                or not principal.is_active
                or binding != _session_binding(principal)
            ):
                request.session.clear()
                return False
            role_rows = await session.execute(
                select(AdminRoleBinding.role).where(AdminRoleBinding.principal_id == principal_id)
            )
            roles = list(role_rows.scalars().all())
            if not roles:
                request.session.clear()
                return False
            grant_rows = await session.execute(
                select(AdminRolePermission.permission).where(AdminRolePermission.role.in_(roles))
            )
            override_rows = await session.execute(
                select(AdminPermissionOverride.permission, AdminPermissionOverride.effect).where(
                    AdminPermissionOverride.principal_id == principal_id
                )
            )
            request.state.admin_roles = roles
            request.state.admin_permissions = effective_permissions(
                roles, grant_rows.scalars().all(), override_rows.tuples().all()
            )
            if request.session.get(_SESSION_ROLES) != roles:
                request.session[_SESSION_ROLES] = roles
        return True


def session_principal_id(request: Request) -> UUID | None:
    raw = request.session.get(_SESSION_PRINCIPAL)
    if not raw:
        return None
    try:
        return UUID(str(raw))
    except ValueError:
        return None


def session_roles(request: Request) -> list[str]:
    current = getattr(request.state, "admin_roles", None)
    if isinstance(current, list):
        return current
    roles = request.session.get(_SESSION_ROLES) or []
    if isinstance(roles, list):
        return [str(r) for r in roles]
    return []


def require_admin_role(request: Request) -> bool:
    return "admin" in session_roles(request)


def require_permission(request: Request, permission: str) -> bool:
    """Only fresh, request-scoped permissions authorize actions."""
    permissions: frozenset[str] = getattr(request.state, "admin_permissions", frozenset())
    return permission in permissions


async def redirect_login(request: Request) -> RedirectResponse:
    return RedirectResponse(request.url_for("admin:login"), status_code=302)
