"""SQLAdmin ModelViews for ops (users, OTP, support, principals)."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar
from uuid import UUID, uuid4

from sqladmin import BaseView, action, expose
from sqladmin.filters import (
    AllUniqueStringValuesFilter,
    BooleanFilter,
    OperationColumnFilter,
)
from sqladmin.flash import Flash
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from wtforms import FileField, PasswordField, SelectField  # type: ignore[import-untyped]
from wtforms.validators import Length, Optional  # type: ignore[import-untyped]

from tourism_backend.api.errors import AppError
from tourism_backend.config import Settings, get_settings
from tourism_backend.modules.achievements.service import after_commit as evaluate_achievements
from tourism_backend.modules.admin.application.audit import record_audit
from tourism_backend.modules.admin.application.passwords import hash_password
from tourism_backend.modules.admin.application.support_ops import operator_reply
from tourism_backend.modules.admin.infrastructure.models import (
    ADMIN_ROLES,
    AdminAuditEvent,
    AdminPrincipal,
    AdminRoleBinding,
)
from tourism_backend.modules.admin.presentation.access_permissions_admin import (
    AccessPermissionsAdmin,
)
from tourism_backend.modules.admin.presentation.achievements_admin import (
    AchievementsOperationsAdmin,
)
from tourism_backend.modules.admin.presentation.antifraud_admin import (
    AntiFraudConfigAdmin,
    RoutePaceViolationAdmin,
    RoutePointsHoldAdmin,
    UserFraudStateAdmin,
    apply_user_fraud_action,
)
from tourism_backend.modules.admin.presentation.app_errors_admin import AppErrorsAdmin
from tourism_backend.modules.admin.presentation.app_update_admin import AppUpdateConfigAdmin
from tourism_backend.modules.admin.presentation.auth import (
    require_admin_role,
    require_permission,
    session_principal_id,
)
from tourism_backend.modules.admin.presentation.datetime_fmt import (
    ADMIN_COLUMN_TYPE_FORMATTERS,
    format_moscow_plain,
)
from tourism_backend.modules.admin.presentation.difficulty_admin import DifficultyFeedbackAdmin
from tourism_backend.modules.admin.presentation.filters import (
    AwaitingOperatorReplyFilter,
    OtpLinkedUserIdFilter,
)
from tourism_backend.modules.admin.presentation.formatters import (
    choice_formatter,
    format_admin_role,
    format_article_block_image,
    format_article_status,
    format_debug_code,
    format_expert_status,
    format_help_review_until,
    format_help_status,
    format_masked_token,
    format_message_author,
    format_place_fk,
    format_place_publication_status,
    format_points_status,
    format_report_reason,
    format_report_status,
    format_report_target_type,
    format_review_body_preview,
    format_review_media_gallery,
    format_review_status,
    format_route_checks,
    format_route_fk,
    format_route_name_with_structure,
    format_route_publication_status,
    format_route_revision_link,
    format_sms_delivery_status,
    format_ticket_awaiting,
    format_ticket_kind,
    format_ticket_status,
    format_user_avatar_name,
    format_user_cover,
    format_user_fk,
    format_user_id_peek,
)
from tourism_backend.modules.admin.presentation.mountain_admin import MountainConfigAdmin
from tourism_backend.modules.admin.presentation.permissions import (
    PermissionedModelView as ModelView,
)
from tourism_backend.modules.admin.presentation.place_prices_admin import PlacePricesAdmin
from tourism_backend.modules.admin.presentation.route_cost_admin import CostConfigAdmin
from tourism_backend.modules.admin.presentation.route_revision_admin import RouteRevisionAdmin
from tourism_backend.modules.admin.presentation.route_structure_admin import RouteStructureAdmin
from tourism_backend.modules.admin.presentation.showcase import FORM_ARGS, guard_assessment
from tourism_backend.modules.admin.presentation.skip_signals_admin import SkipSignalsAdmin
from tourism_backend.modules.admin.presentation.stats_admin import StatsAdmin
from tourism_backend.modules.admin.presentation.transit_admin import TransitAdmin, TransitLineAdmin
from tourism_backend.modules.companions.application.groups import cancel_groups_for_route
from tourism_backend.modules.content.application import article_comment_service, article_service
from tourism_backend.modules.content.infrastructure.models import (
    Article,
    ArticleBlock,
    ArticleComment,
)
from tourism_backend.modules.geography.infrastructure.models import (
    Country,
    Locality,
    Region,
)
from tourism_backend.modules.identity.application import media as identity_media
from tourism_backend.modules.identity.application.display_name import (
    DISPLAY_NAME_MAX_LENGTH,
    DISPLAY_NAME_MIN_LENGTH,
    validate_display_name,
)
from tourism_backend.modules.identity.application.schemas import normalize_ru_phone
from tourism_backend.modules.identity.infrastructure.models import (
    EXPERT_RANK_ID,
    Achievement,
    AchievementAdminAction,
    AuthOtpChallenge,
    AuthPhoneChangeChallenge,
    SmsDeliveryJob,
    TravelRank,
    User,
    UserAchievement,
    UserExpertStatusEvent,
)
from tourism_backend.modules.media.application import service as media_service
from tourism_backend.modules.media.application.service import resolve_urls
from tourism_backend.modules.media.infrastructure.models import MediaAttachment
from tourism_backend.modules.moderation.application import service as moderation_service
from tourism_backend.modules.moderation.infrastructure.models import ContentReport
from tourism_backend.modules.notifications.application import service as notifications_service
from tourism_backend.modules.notifications.infrastructure.models import (
    DeviceToken,
    Notification,
)
from tourism_backend.modules.places.application import review_service as place_review_service
from tourism_backend.modules.places.application.publication_readiness import (
    is_ready_for_publication,
    publication_blockers,
)
from tourism_backend.modules.places.application.publication_service import facts_for_places
from tourism_backend.modules.places.infrastructure.models import (
    Category,
    Place,
    PlaceImage,
    PlaceReview,
    RoadEvent,
)
from tourism_backend.modules.recommendations.infrastructure.models import (
    RouteRecommendationDeckItem,
    RouteRecommendationFeedback,
)
from tourism_backend.modules.route_execution.infrastructure.models import (
    RouteExecution,
    RouteExecutionStop,
)
from tourism_backend.modules.routes.application import review_service
from tourism_backend.modules.routes.application.coauthors import rows as coauthor_rows
from tourism_backend.modules.routes.application.difficulty import level_from_legacy
from tourism_backend.modules.routes.application.rejection import (
    RejectionReason,
)
from tourism_backend.modules.routes.application.rejection import (
    clean_note as clean_route_moderator_note,
)
from tourism_backend.modules.routes.application.rejection import (
    reason_by_code as route_rejection_reason,
)
from tourism_backend.modules.routes.application.rejection import (
    rejection_text as route_rejection_text,
)
from tourism_backend.modules.routes.application.route_revisions import (
    apply_revision as apply_route_revision,
)
from tourism_backend.modules.routes.infrastructure.models import Route, RouteReview
from tourism_backend.modules.runtime_config.application.service import (
    AI_PROVIDER_KEY,
    SMS_PROVIDER_KEY,
    SMS_SENDER_KEY,
    SMS_TEMPLATE_KEY,
    get_runtime_setting,
    set_runtime_setting,
    validate_sms_sender,
    validate_sms_template,
)
from tourism_backend.modules.runtime_config.infrastructure.models import CompanyDetails
from tourism_backend.modules.subscriptions.application import service as travel_plus_service
from tourism_backend.modules.subscriptions.infrastructure.models import TravelPlusSubscription
from tourism_backend.modules.support.application import service as support_service
from tourism_backend.modules.support.application.help_index_job import (
    help_index_job,
    index_coverage,
)
from tourism_backend.modules.support.application.help_publication import (
    DEFAULT_REVIEW_DAYS,
    extend_review,
    publish_revisions,
    withdraw_revisions,
)
from tourism_backend.modules.support.application.help_semantic import MINILM_ALIASES
from tourism_backend.modules.support.infrastructure.help_models import SupportHelpRevision
from tourism_backend.modules.support.infrastructure.models import SupportMessage, SupportTicket


async def _preload_user_names(session_maker: Any, user_ids: list[UUID]) -> dict[UUID, str]:
    ids = list({uid for uid in user_ids if uid is not None})
    if not ids:
        return {}
    async with session_maker(expire_on_commit=False) as session:
        rows = (await session.scalars(select(User).where(User.id.in_(ids)))).all()
    return {row.id: row.display_name for row in rows}


async def _preload_route_names(session_maker: Any, route_ids: list[UUID]) -> dict[UUID, str]:
    ids = list({rid for rid in route_ids if rid is not None})
    if not ids:
        return {}
    async with session_maker(expire_on_commit=False) as session:
        rows = (await session.scalars(select(Route).where(Route.id.in_(ids)))).all()
    return {row.id: row.name for row in rows}


async def _preload_place_names(session_maker: Any, place_ids: list[UUID]) -> dict[UUID, str]:
    ids = list({place_id for place_id in place_ids if place_id is not None})
    if not ids:
        return {}
    async with session_maker(expire_on_commit=False) as session:
        rows = (await session.scalars(select(Place).where(Place.id.in_(ids)))).all()
    return {row.id: row.name for row in rows}


async def _preload_review_media(
    session_maker: Any,
    review_ids: list[UUID],
    *,
    entity_type: str = "review",
) -> dict[UUID, list[str]]:
    ids = list({review_id for review_id in review_ids if review_id is not None})
    if not ids:
        return {}
    async with session_maker(expire_on_commit=False) as session:
        rows = list(
            (
                await session.scalars(
                    select(MediaAttachment)
                    .where(
                        MediaAttachment.entity_type == entity_type,
                        MediaAttachment.entity_id.in_(ids),
                        MediaAttachment.role == "gallery",
                        MediaAttachment.status == "active",
                    )
                    .order_by(
                        MediaAttachment.entity_id,
                        MediaAttachment.sort_order,
                        MediaAttachment.created_at,
                    )
                )
            ).all()
        )
    result: dict[UUID, list[str]] = {}
    for row in rows:
        result.setdefault(row.entity_id, []).append(row.public_path)
    return result


async def _preload_article_block_media(
    session_maker: Any,
    attachment_ids: list[UUID],
) -> dict[UUID, str]:
    """Map media-attachment id -> public path for article image blocks.

    Keyed by the attachment id (not the block id) because that is what the
    block row carries and what the formatter has on hand.
    """
    ids = list({item for item in attachment_ids if item is not None})
    if not ids:
        return {}
    async with session_maker(expire_on_commit=False) as session:
        rows = list(
            (
                await session.scalars(
                    select(MediaAttachment).where(
                        MediaAttachment.id.in_(ids),
                        MediaAttachment.status == "active",
                    )
                )
            ).all()
        )
    return {row.id: row.public_path for row in rows}


# Everything an operator fills in that the app then *reads as settings*
# rather than as content: the company card behind «О приложении» /
# «Контактная информация» and the runtime AI switches. Kept as one block so
# these are not hunted for among articles and comments.
ADMIN_APP_SETTINGS_CATEGORY = "Настройки приложения"
ADMIN_APP_SETTINGS_ICON = "fa-solid fa-sliders"

_AUTHOR_RU = {
    "user": "Пользователь",
    "operator": "Оператор",
    "assistant": "Ассистент",
    "system": "Система",
}


async def _rank_id_for_expert_toggle(session: Any, *, user: User, is_expert: bool) -> UUID:
    """Rank to assign alongside an is_expert change.

    Granting expert moves the user onto the dedicated "Эксперт" rank;
    revoking it falls back to whatever their travel_points actually earn.
    """
    if is_expert:
        return EXPERT_RANK_ID
    fallback = await session.scalar(
        select(TravelRank)
        .where(TravelRank.min_points <= user.travel_points, TravelRank.id != EXPERT_RANK_ID)
        .order_by(TravelRank.min_points.desc())
        .limit(1)
    )
    return fallback.id if fallback is not None else user.rank_id


def _read_upload_bytes(value: Any) -> bytes | None:
    """Accept WTForms FileStorage / Starlette UploadFile / raw bytes."""
    if value is None or value == "":
        return None
    filename = getattr(value, "filename", None)
    if filename is not None and str(filename).strip() == "":
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    # Starlette's UploadFile.read() is async; its underlying file reads sync.
    value = getattr(value, "file", None) or value
    read = getattr(value, "read", None)
    if not callable(read):
        return None
    raw = read()
    if hasattr(value, "seek"):
        with contextlib.suppress(OSError):
            value.seek(0)
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray)):
        return None
    return bytes(raw) if raw else None


class UserAdmin(ModelView, model=User):
    category = "Пользователи"
    category_icon = "fa-solid fa-user-group"
    name = "Пользователь"
    name_plural = "Пользователи"
    icon = "fa-solid fa-users"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        User.id,
        User.display_name,
        User.phone_e164,
        User.travel_points,
        User.rank_id,
        User.created_at,
        User.updated_at,
        User.notify_push_enabled,
        User.is_expert,
        User.travel_plus_active,
    ]
    column_labels = {
        User.id: "Баннер",
        User.display_name: "Профиль",
        User.phone_e164: "Телефон",
        User.travel_points: "ТП",
        User.rank_id: "Звание",
        User.created_at: "Создан",
        User.updated_at: "Обновлён",
        User.notify_push_enabled: "Push",
        User.is_expert: "Эксперт",
        User.travel_plus_active: "Travel+",
        User.travel_plus_expires_at: "Travel+ до",
        User.travel_plus_plan: "Travel+ план",
        User.notify_sms_enabled: "SMS",
        User.notify_haptics_enabled: "Тактильность",
        User.is_internal_account: "Аккаунт команды",
    }
    column_formatters = {
        User.id: format_user_cover,
        User.display_name: format_user_avatar_name,
        User.notify_push_enabled: lambda m, _a: "Да" if m.notify_push_enabled else "Нет",
        User.is_expert: format_expert_status,
        User.travel_plus_active: lambda m, _a: "Да" if m.travel_plus_active else "Нет",
    }
    column_formatters_detail = {
        User.id: format_user_cover,
        User.display_name: format_user_avatar_name,
    }
    column_searchable_list = [User.display_name, User.phone_e164]
    column_sortable_list = [
        User.created_at,
        User.updated_at,
        User.display_name,
        User.travel_points,
        User.rank_id,
        User.phone_e164,
    ]
    column_default_sort = (User.created_at, True)
    column_filters = [
        OperationColumnFilter(User.phone_e164, title="Телефон"),
        OperationColumnFilter(User.display_name, title="Имя"),
        OperationColumnFilter(User.id, title="ID пользователя"),
    ]
    form_columns = [
        User.display_name,
        User.phone_e164,
        User.notify_push_enabled,
        User.notify_sms_enabled,
        User.notify_haptics_enabled,
        User.is_expert,
        User.is_internal_account,
    ]
    form_args = {
        "display_name": {
            "label": "Имя",
            "validators": [Length(min=DISPLAY_NAME_MIN_LENGTH, max=DISPLAY_NAME_MAX_LENGTH)],
        },
        "phone_e164": {"label": "Телефон"},
        "notify_push_enabled": {"label": "Push"},
        "notify_sms_enabled": {"label": "SMS"},
        "notify_haptics_enabled": {"label": "Тактильность"},
        "is_expert": {"label": "Эксперт"},
        "is_internal_account": {
            "label": "Аккаунт команды",
            "description": "Действия не учитываются в популярности мест и маршрутов",
        },
    }
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def _notify_expert_status(
        self,
        session: Any,
        *,
        user_id: UUID,
        is_expert: bool,
    ) -> None:
        notification = await notifications_service.create_expert_status_notification(
            session,
            user_id=user_id,
            is_expert=is_expert,
        )
        await notifications_service.maybe_push_notification(
            session,
            get_settings(),
            user_id=user_id,
            kind=notification.kind,
            title=notification.title,
            body=notification.body,
            target_type="user",
            target_id=user_id,
        )

    async def _set_expert_status(self, request: Request, *, is_expert: bool) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        user_ids: list[UUID] = []
        for raw in request.query_params.get("pks", "").split(","):
            with contextlib.suppress(ValueError):
                user_ids.append(UUID(raw.strip()))
        if user_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                users = list(
                    (await session.scalars(select(User).where(User.id.in_(user_ids)))).all()
                )
                changed_at = datetime.now(UTC)
                for user in users:
                    if user.is_expert == is_expert:
                        continue
                    user.is_expert = is_expert
                    user.rank_id = await _rank_id_for_expert_toggle(
                        session, user=user, is_expert=is_expert
                    )
                    user.updated_at = changed_at
                    session.add(
                        UserExpertStatusEvent(
                            id=uuid4(),
                            user_id=user.id,
                            is_expert=is_expert,
                            changed_by_principal_id=actor_id,
                            changed_at=changed_at,
                        )
                    )
                    await self._notify_expert_status(
                        session,
                        user_id=user.id,
                        is_expert=is_expert,
                    )
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=(
                            "admin.user_grant_expert" if is_expert else "admin.user_revoke_expert"
                        ),
                        entity_type="user",
                        entity_id=str(user.id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="antifraud_block_24h",
        label="Анти-фрод: заблокировать на 24 часа",
        confirmation_message="Запретить выбранным пользователям запуск маршрутов на 24 часа?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def antifraud_block_24h(self, request: Request) -> Response:
        return await apply_user_fraud_action(
            request, self.session_maker, kind="block_24h", identity=self.identity
        )

    @action(
        name="antifraud_trust",
        label="Анти-фрод: сделать доверенным",
        confirmation_message="Исключить выбранных пользователей из проверки темпа?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def antifraud_trust(self, request: Request) -> Response:
        return await apply_user_fraud_action(
            request, self.session_maker, kind="trust", identity=self.identity
        )

    @action(
        name="grant_expert",
        label="Выдать статус эксперта",
        confirmation_message="Выдать выбранным пользователям статус эксперта?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def grant_expert(self, request: Request) -> Response:
        return await self._set_expert_status(request, is_expert=True)

    @action(
        name="revoke_expert",
        label="Снять статус эксперта",
        confirmation_message="Снять у выбранных пользователей статус эксперта?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def revoke_expert(self, request: Request) -> Response:
        return await self._set_expert_status(request, is_expert=False)

    async def _set_travel_plus(
        self,
        request: Request,
        *,
        plan: str | None,
    ) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        user_ids: list[UUID] = []
        for raw in request.query_params.get("pks", "").split(","):
            with contextlib.suppress(ValueError):
                user_ids.append(UUID(raw.strip()))
        if user_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                for user_id in user_ids:
                    if plan is None:
                        await travel_plus_service.cancel_travel_plus(
                            session,
                            user_id=user_id,
                            created_by_principal_id=actor_id,
                            commit=False,
                        )
                        action = "admin.user_revoke_travel_plus"
                    else:
                        await travel_plus_service.activate_travel_plus(
                            session,
                            user_id=user_id,
                            plan=plan,
                            source="admin",
                            created_by_principal_id=actor_id,
                            commit=False,
                        )
                        action = "admin.user_grant_travel_plus"
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=action,
                        entity_type="user",
                        entity_id=str(user_id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="grant_travel_plus_monthly",
        label="Выдать Travel+ (месяц)",
        confirmation_message="Выдать выбранным пользователям Travel+ на месяц?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def grant_travel_plus_monthly(self, request: Request) -> Response:
        return await self._set_travel_plus(request, plan="monthly")

    @action(
        name="grant_travel_plus_yearly",
        label="Выдать Travel+ (год)",
        confirmation_message="Выдать выбранным пользователям Travel+ на год?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def grant_travel_plus_yearly(self, request: Request) -> Response:
        return await self._set_travel_plus(request, plan="yearly")

    @action(
        name="revoke_travel_plus",
        label="Снять Travel+",
        confirmation_message="Снять Travel+ у выбранных пользователей?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def revoke_travel_plus(self, request: Request) -> Response:
        return await self._set_travel_plus(request, plan=None)

    async def scaffold_form(self, rules: Any = None) -> Any:
        form_cls = await super().scaffold_form(rules)

        class _Form(form_cls):  # type: ignore[misc,valid-type]
            avatar_file = FileField(
                "Аватар",
                validators=[Optional()],
                description="JPEG / PNG / WebP, до 5 МБ. Пусто = без изменения.",
            )
            cover_file = FileField(
                "Баннер",
                validators=[Optional()],
                description="JPEG / PNG / WebP, до 5 МБ. Пусто = без изменения.",
            )

        return _Form

    async def get_object_for_edit(self, request: Request) -> Any:
        model = await super().get_object_for_edit(request)
        if model is not None:
            # sqladmin keeps an empty upload by reading the model attribute of
            # the same name; these are form-only fields, so say «no file».
            model.avatar_file = None
            model.cover_file = None
        return model

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        ids = [row.id for row in pagination.rows]
        media: dict[UUID, dict[str, str | None]] = {
            uid: {"avatar": None, "cover": None} for uid in ids
        }
        if ids:
            async with self.session_maker(expire_on_commit=False) as session:
                avatars = await resolve_urls(
                    session, entity_type="user", entity_ids=ids, role="avatar"
                )
                covers = await resolve_urls(
                    session, entity_type="user", entity_ids=ids, role="cover"
                )
            for uid in ids:
                media[uid] = {
                    "avatar": avatars.get(uid),
                    "cover": covers.get(uid),
                }
        request.state.user_media = media
        return pagination

    async def get_object_for_details(self, request: Request) -> Any:
        model = await super().get_object_for_details(request)
        if model is not None:
            async with self.session_maker(expire_on_commit=False) as session:
                avatars = await resolve_urls(
                    session, entity_type="user", entity_ids=[model.id], role="avatar"
                )
                covers = await resolve_urls(
                    session, entity_type="user", entity_ids=[model.id], role="cover"
                )
            request.state.user_media = {
                model.id: {
                    "avatar": avatars.get(model.id),
                    "cover": covers.get(model.id),
                }
            }
        return model

    async def update_model(self, request: Request, pk: Any, data: dict[str, Any]) -> Any:
        actor_id = session_principal_id(request)
        try:
            display_name = validate_display_name(str(data.get("display_name") or ""))
        except ValueError as exc:
            raise AppError(
                code="validation_error",
                message=str(exc),
                status_code=400,
            ) from exc
        try:
            phone = normalize_ru_phone(str(data.get("phone_e164") or ""))
        except ValueError as exc:
            raise AppError(
                code="validation_error",
                message="Invalid phone",
                status_code=400,
            ) from exc
        if not phone.startswith("+7") or len(phone) != 12 or not phone[1:].isdigit():
            raise AppError(
                code="validation_error",
                message="phone must match +7XXXXXXXXXX",
                status_code=400,
            )

        # travel_points are auto-awarded — ignore any posted value.
        if "travel_points" in data:
            data = {k: v for k, v in data.items() if k != "travel_points"}

        avatar_bytes = _read_upload_bytes(data.get("avatar_file"))
        cover_bytes = _read_upload_bytes(data.get("cover_file"))

        async with self.session_maker(expire_on_commit=False) as session:
            user = await session.get(User, UUID(str(pk)))
            if user is None:
                raise AppError(code="not_found", message="User not found", status_code=404)
            clash = await session.execute(
                select(User.id).where(User.phone_e164 == phone, User.id != user.id).limit(1)
            )
            if clash.scalar_one_or_none() is not None:
                raise AppError(
                    code="conflict",
                    message="Phone already in use",
                    status_code=409,
                )
            previous_is_expert = user.is_expert
            next_is_expert = bool(data.get("is_expert"))
            user.display_name = display_name
            user.phone_e164 = phone
            user.notify_push_enabled = bool(data.get("notify_push_enabled"))
            user.notify_sms_enabled = bool(data.get("notify_sms_enabled"))
            user.notify_haptics_enabled = bool(data.get("notify_haptics_enabled"))
            user.is_expert = next_is_expert
            user.updated_at = datetime.now(UTC)
            if previous_is_expert != next_is_expert:
                user.rank_id = await _rank_id_for_expert_toggle(
                    session, user=user, is_expert=next_is_expert
                )
                session.add(
                    UserExpertStatusEvent(
                        id=uuid4(),
                        user_id=user.id,
                        is_expert=next_is_expert,
                        changed_by_principal_id=actor_id,
                        changed_at=user.updated_at,
                    )
                )
                await self._notify_expert_status(
                    session,
                    user_id=user.id,
                    is_expert=next_is_expert,
                )

            for kind, payload in (("avatar", avatar_bytes), ("cover", cover_bytes)):
                if payload is None:
                    continue
                saved = identity_media.save_profile_image_bytes(payload, user_id=user.id, kind=kind)
                await media_service.replace_attachment(
                    session,
                    entity_type="user",
                    entity_id=user.id,
                    role=kind,
                    storage_key=saved.storage_key,
                    content_type=saved.content_type,
                    byte_size=saved.byte_size,
                    width=saved.width,
                    height=saved.height,
                    uploaded_by_user_id=user.id,
                )

            await record_audit(
                session,
                actor_id=actor_id,
                action="admin.user_update",
                entity_type="user",
                entity_id=str(user.id),
                ip=request.client.host if request.client else None,
            )
            await session.commit()
            await session.refresh(user)
            return user


def _otp_columns(*, show_debug_code: bool) -> list[Any]:
    cols: list[Any] = [
        AuthOtpChallenge.id,
        AuthOtpChallenge.phone_e164,
        AuthOtpChallenge.display_name,
        AuthOtpChallenge.expires_at,
        AuthOtpChallenge.attempts,
        AuthOtpChallenge.consumed_at,
        AuthOtpChallenge.created_at,
    ]
    if show_debug_code:
        cols.insert(3, AuthOtpChallenge.debug_code)
    return cols


def _phone_change_columns(*, show_debug_code: bool) -> list[Any]:
    cols: list[Any] = [
        AuthPhoneChangeChallenge.id,
        AuthPhoneChangeChallenge.user_id,
        AuthPhoneChangeChallenge.phone_e164,
        AuthPhoneChangeChallenge.expires_at,
        AuthPhoneChangeChallenge.attempts,
        AuthPhoneChangeChallenge.consumed_at,
        AuthPhoneChangeChallenge.created_at,
    ]
    if show_debug_code:
        cols.insert(3, AuthPhoneChangeChallenge.debug_code)
    return cols


class TravelRankAdmin(ModelView, model=TravelRank):
    category = "Пользователи"
    name = "Звание"
    name_plural = "Звания"
    icon = "fa-solid fa-ranking-star"
    column_list = [
        TravelRank.sort_order,
        TravelRank.title,
        TravelRank.slug,
        TravelRank.min_points,
        TravelRank.next_rank_points,
    ]
    column_labels = {
        TravelRank.sort_order: "Порядок",
        TravelRank.title: "Название",
        TravelRank.slug: "Код",
        TravelRank.min_points: "От ТП",
        TravelRank.next_rank_points: "Следующее звание, ТП",
    }
    column_default_sort = (TravelRank.sort_order, False)
    can_create = False
    can_delete = False
    can_export = False


class SupportTicketAdmin(ModelView, model=SupportTicket):
    category = "Поддержка"
    category_icon = "fa-solid fa-headset"
    name = "Тикет"
    name_plural = "Тикеты"
    icon = "fa-solid fa-ticket"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        SupportTicket.last_human_author,
        SupportTicket.id,
        SupportTicket.user_id,
        SupportTicket.kind,
        SupportTicket.subject,
        SupportTicket.status,
        SupportTicket.last_message_at,
        SupportTicket.updated_at,
        SupportTicket.created_at,
    ]
    column_labels = {
        SupportTicket.last_human_author: "Ответ",
        SupportTicket.id: "ID",
        SupportTicket.user_id: "Пользователь",
        SupportTicket.kind: "Тип",
        SupportTicket.subject: "Тема",
        SupportTicket.status: "Статус",
        SupportTicket.last_message_at: "Последнее сообщение",
        SupportTicket.created_at: "Создан",
        SupportTicket.updated_at: "Обновлён",
    }
    column_formatters = {
        SupportTicket.status: format_ticket_status,
        SupportTicket.kind: format_ticket_kind,
        SupportTicket.user_id: format_user_id_peek,
        SupportTicket.last_human_author: format_ticket_awaiting,
    }
    column_formatters_detail = {
        SupportTicket.user_id: format_user_id_peek,
        SupportTicket.status: format_ticket_status,
        SupportTicket.kind: format_ticket_kind,
    }
    column_searchable_list = [SupportTicket.subject]
    column_sortable_list = [
        SupportTicket.last_message_at,
        SupportTicket.updated_at,
        SupportTicket.created_at,
        SupportTicket.status,
        SupportTicket.kind,
        SupportTicket.subject,
    ]
    column_default_sort = (SupportTicket.last_message_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(SupportTicket.status),
        AllUniqueStringValuesFilter(SupportTicket.kind),
        OperationColumnFilter(SupportTicket.user_id, title="ID пользователя"),
        AwaitingOperatorReplyFilter(),
    ]
    form_columns = [SupportTicket.status]
    can_create = False
    can_delete = False
    can_edit = True
    page_size = 50
    details_template = "sqladmin/support_chat.html"

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.user_id for row in pagination.rows],
        )
        return pagination

    async def _load_chat_messages(self, ticket_id: UUID) -> Sequence[dict[str, str]]:
        messages: list[dict[str, str]] = []
        async with self.session_maker(expire_on_commit=False) as session:
            result = await session.execute(
                select(SupportMessage)
                .where(SupportMessage.ticket_id == ticket_id)
                .order_by(SupportMessage.created_at.asc())
            )
            for msg in result.scalars().all():
                messages.append(
                    {
                        "id": str(msg.id),
                        "author": _AUTHOR_RU.get(msg.author, msg.author),
                        "author_key": msg.author,
                        "body": msg.body,
                        "created_at": format_moscow_plain(msg.created_at),
                    }
                )
        return messages

    async def get_object_for_details(self, request: Request) -> Any:
        model = await super().get_object_for_details(request)
        if model is not None:
            request.state.support_chat_messages = await self._load_chat_messages(model.id)
            async with self.session_maker(expire_on_commit=False) as session:
                request.state.support_chat_attachments = await support_service._load_attachments(
                    session, model.id
                )
        else:
            request.state.support_chat_messages = []
            request.state.support_chat_attachments = []
        return model

    @expose("/attachments/{ticket_id}/{attachment_id}", methods=["GET"])
    async def attachment_content(self, request: Request) -> Response:
        # PermissionedAdmin authenticates the cookie and requires support.read.
        try:
            ticket_id = UUID(request.path_params["ticket_id"])
            attachment_id = UUID(request.path_params["attachment_id"])
        except ValueError:
            return Response(status_code=404)
        async with self.session_maker(expire_on_commit=False) as session:
            try:
                return await support_service.attachment_content(
                    session, ticket_id, attachment_id, owner_id=None
                )
            except AppError as error:
                # SQLAdmin is a mounted Starlette app, outside the API's
                # AppError handler. Do not turn a missing file into a 500.
                return Response(status_code=error.status_code)

    @action(
        name="reply_as_operator",
        label="Ответить как оператор",
        confirmation_message="Открыть чат выбранного тикета?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reply_as_operator(self, request: Request) -> Response:
        pks = request.query_params.get("pks", "")
        ticket_id = pks.split(",")[0].strip() if pks else ""
        if ticket_id:
            return RedirectResponse(
                str(request.url_for("admin:details", identity="support-ticket", pk=ticket_id)),
                status_code=302,
            )
        return RedirectResponse(
            str(request.url_for("admin:list", identity="support-ticket")),
            status_code=302,
        )

    @expose("/messages/{pk}", methods=["GET"])
    async def list_messages(self, request: Request) -> Response:
        """JSON poll endpoint for live chat updates on the details page."""
        if session_principal_id(request) is None:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)

        pk = str(request.path_params.get("pk") or "").strip()
        try:
            ticket_id = UUID(pk)
        except (TypeError, ValueError) as exc:
            raise AppError(
                code="validation_error",
                message="ticket_id must be a UUID",
                status_code=400,
            ) from exc

        async with self.session_maker(expire_on_commit=False) as session:
            ticket = await session.get(SupportTicket, ticket_id)
            if ticket is None:
                return JSONResponse({"detail": "not_found"}, status_code=404)
            ticket_status = ticket.status

        messages = await self._load_chat_messages(ticket_id)
        return JSONResponse(
            {
                "ticket_id": str(ticket_id),
                "status": ticket_status,
                "messages": messages,
            }
        )

    @expose("/reply/{pk}", methods=["POST"])
    async def post_reply(self, request: Request) -> Response:
        """Compose box on the chat details page — not SQLAdmin model create."""
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)

        pk = str(request.path_params.get("pk") or "").strip()
        try:
            ticket_id = UUID(pk)
        except (TypeError, ValueError) as exc:
            raise AppError(
                code="validation_error",
                message="ticket_id must be a UUID",
                status_code=400,
            ) from exc

        form = await request.form()
        body = str(form.get("body") or "")
        client_ip = request.client.host if request.client else None
        details_url = str(
            request.url_for("admin:details", identity="support-ticket", pk=str(ticket_id))
        )
        try:
            async with self.session_maker(expire_on_commit=False) as session:
                await operator_reply(
                    session,
                    ticket_id=ticket_id,
                    body=body,
                    actor_id=actor_id,
                    ip=client_ip,
                    settings=request.app.state.settings,
                )
        except AppError:
            # Stay in the chat thread; operator can retry after fixing body/status.
            return RedirectResponse(details_url, status_code=303)
        return RedirectResponse(details_url, status_code=303)


class SupportMessageAdmin(ModelView, model=SupportMessage):
    category = "Поддержка"
    category_icon = "fa-solid fa-headset"
    name = "Сообщение"
    name_plural = "Сообщения"
    icon = "fa-solid fa-comments"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        SupportMessage.id,
        SupportMessage.ticket_id,
        SupportMessage.author,
        SupportMessage.body,
        SupportMessage.created_at,
    ]
    column_labels = {
        SupportMessage.id: "ID",
        SupportMessage.ticket_id: "Тикет",
        SupportMessage.author: "Автор",
        SupportMessage.body: "Текст",
        SupportMessage.created_at: "Создано",
    }
    column_formatters = {
        SupportMessage.author: format_message_author,
    }
    column_searchable_list = [SupportMessage.body]
    column_sortable_list = [SupportMessage.created_at, SupportMessage.author]
    column_default_sort = (SupportMessage.created_at, True)
    column_filters = [
        AllUniqueStringValuesFilter(SupportMessage.author),
        OperationColumnFilter(SupportMessage.ticket_id, title="ID тикета"),
    ]
    form_columns = [SupportMessage.ticket_id, SupportMessage.body]
    form_args = {
        "ticket_id": {"label": "Тикет"},
        "body": {"label": "Ответ оператора"},
    }
    can_create = True
    can_edit = False
    can_delete = False
    page_size = 50

    async def insert_model(self, request: Request, data: dict[str, Any]) -> Any:
        actor_id = session_principal_id(request)
        if actor_id is None:
            raise AppError(code="unauthorized", message="Not authenticated", status_code=401)

        ticket_raw: Any = data.get("ticket_id")
        body = str(data.get("body") or "")
        if not ticket_raw:
            ticket_raw = request.query_params.get("ticket_id")
        related_id = getattr(ticket_raw, "id", None)
        if related_id is not None:
            ticket_raw = related_id
        try:
            ticket_id = ticket_raw if isinstance(ticket_raw, UUID) else UUID(str(ticket_raw))
        except (TypeError, ValueError) as exc:
            raise AppError(
                code="validation_error",
                message="ticket_id must be a UUID",
                status_code=400,
            ) from exc

        client_ip = request.client.host if request.client else None
        async with self.session_maker(expire_on_commit=False) as session:
            message = await operator_reply(
                session,
                ticket_id=ticket_id,
                body=body,
                actor_id=actor_id,
                ip=client_ip,
                settings=request.app.state.settings,
            )
        # Return to ticket chat thread after reply.
        request.state._sqladmin_after_change_response = RedirectResponse(
            str(
                request.url_for(
                    "admin:details",
                    identity="support-ticket",
                    pk=str(ticket_id),
                )
            ),
            status_code=303,
        )
        return message


class AdminPrincipalAdmin(ModelView, model=AdminPrincipal):
    category = "Доступ"
    category_icon = "fa-solid fa-shield-halved"
    name = "Оператор"
    name_plural = "Операторы"
    icon = "fa-solid fa-user-shield"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        AdminPrincipal.id,
        AdminPrincipal.login,
        AdminPrincipal.is_active,
        AdminPrincipal.created_at,
        AdminPrincipal.updated_at,
    ]
    column_labels = {
        AdminPrincipal.id: "ID",
        AdminPrincipal.login: "Логин",
        AdminPrincipal.is_active: "Активен",
        AdminPrincipal.created_at: "Создан",
        AdminPrincipal.updated_at: "Обновлён",
    }
    column_formatters = {
        AdminPrincipal.is_active: lambda m, _a: "Да" if m.is_active else "Нет",
    }
    column_details_exclude_list = [AdminPrincipal.password_hash]
    form_columns = [AdminPrincipal.login, AdminPrincipal.is_active]
    form_args = {
        "login": {"label": "Логин"},
        "is_active": {
            "label": "Активен",
            "description": "После создания назначьте сотруднику роль в разделе «Роли».",
        },
    }
    can_create = True
    can_edit = True
    can_delete = False
    page_size = 50

    def is_accessible(self, request: Request) -> bool:
        return require_admin_role(request)

    def is_visible(self, request: Request) -> bool:
        return require_admin_role(request)

    async def scaffold_form(self, rules: Any = None) -> Any:
        form_cls = await super().scaffold_form(rules)

        class _Form(form_cls):  # type: ignore[misc,valid-type]
            password = PasswordField(
                "Пароль",
                validators=[Optional(), Length(min=0, max=128)],
                description="≥12 символов при создании; пусто при edit = без смены",
            )

        return _Form

    async def insert_model(self, request: Request, data: dict[str, Any]) -> Any:
        actor_id = session_principal_id(request)
        login = str(data.get("login") or "").strip()
        password = str(data.get("password") or "")
        is_active = bool(data.get("is_active", True))
        if not login or len(login) > 64:
            raise AppError(code="validation_error", message="Invalid login", status_code=400)
        if len(password) < 12:
            raise AppError(
                code="validation_error",
                message="Password must be at least 12 characters",
                status_code=400,
            )
        now = datetime.now(UTC)
        principal = AdminPrincipal(
            id=uuid4(),
            login=login,
            password_hash=hash_password(password),
            is_active=is_active,
            created_at=now,
            updated_at=now,
        )
        async with self.session_maker(expire_on_commit=False) as session:
            session.add(principal)
            await session.flush()
            await record_audit(
                session,
                actor_id=actor_id,
                action="admin.principal_create",
                entity_type="admin_principal",
                entity_id=str(principal.id),
                ip=request.client.host if request.client else None,
            )
            await session.commit()
            await session.refresh(principal)
            return principal

    async def update_model(self, request: Request, pk: Any, data: dict[str, Any]) -> Any:
        actor_id = session_principal_id(request)
        password = str(data.get("password") or "")
        login = str(data.get("login") or "").strip()
        async with self.session_maker(expire_on_commit=False) as session:
            principal = await session.get(AdminPrincipal, UUID(str(pk)))
            if principal is None:
                raise AppError(code="not_found", message="Principal not found", status_code=404)
            if login:
                principal.login = login[:64]
            if "is_active" in data:
                new_active = bool(data.get("is_active"))
                if principal.is_active and not new_active:
                    has_admin_role = await session.scalar(
                        select(AdminRoleBinding.id).where(
                            AdminRoleBinding.principal_id == principal.id,
                            AdminRoleBinding.role == "admin",
                        )
                    )
                    if has_admin_role is not None:
                        other_admin = await session.scalar(
                            select(AdminRoleBinding.id)
                            .join(
                                AdminPrincipal,
                                AdminPrincipal.id == AdminRoleBinding.principal_id,
                            )
                            .where(
                                AdminRoleBinding.role == "admin",
                                AdminRoleBinding.principal_id != principal.id,
                                AdminPrincipal.is_active.is_(True),
                            )
                            .limit(1)
                        )
                        if other_admin is None:
                            raise AppError(
                                code="last_admin",
                                message="Cannot disable the last admin",
                                status_code=409,
                            )
                principal.is_active = new_active
            if password:
                if len(password) < 12:
                    raise AppError(
                        code="validation_error",
                        message="Password must be at least 12 characters",
                        status_code=400,
                    )
                principal.password_hash = hash_password(password)
            principal.updated_at = datetime.now(UTC)
            await record_audit(
                session,
                actor_id=actor_id,
                action="admin.principal_update",
                entity_type="admin_principal",
                entity_id=str(principal.id),
                ip=request.client.host if request.client else None,
            )
            await session.commit()
            await session.refresh(principal)
            return principal


class AdminRoleBindingAdmin(ModelView, model=AdminRoleBinding):
    category = "Доступ"
    category_icon = "fa-solid fa-shield-halved"
    name = "Роль"
    name_plural = "Роли"
    icon = "fa-solid fa-key"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        AdminRoleBinding.id,
        AdminRoleBinding.principal_id,
        AdminRoleBinding.role,
        AdminRoleBinding.created_at,
    ]
    column_labels = {
        AdminRoleBinding.id: "ID",
        AdminRoleBinding.principal_id: "Оператор",
        AdminRoleBinding.role: "Роль",
        AdminRoleBinding.created_at: "Создана",
    }
    column_formatters = {
        AdminRoleBinding.role: format_admin_role,
    }
    form_columns = [
        AdminRoleBinding.principal_id,
        AdminRoleBinding.role,
    ]
    form_overrides = {"role": SelectField}
    form_args = {
        "role": {
            "label": "Роль",
            "choices": [
                ("support", "Поддержка"),
                ("route_manager", "Менеджер маршрутов"),
                ("content_manager", "Контент-менеджер"),
                ("admin", "Администратор"),
                ("ops", "Оператор поддержки (старые учётные записи)"),
            ],
        },
    }
    can_create = True
    can_edit = False
    can_delete = True
    page_size = 50

    def is_accessible(self, request: Request) -> bool:
        return require_admin_role(request)

    def is_visible(self, request: Request) -> bool:
        return require_admin_role(request)

    async def scaffold_form(self, rules: Any = None) -> Any:
        form_cls = await super().scaffold_form(rules)
        async with self.session_maker() as session:
            result = await session.execute(
                select(AdminPrincipal.id, AdminPrincipal.login)
                .where(AdminPrincipal.is_active.is_(True))
                .order_by(AdminPrincipal.login)
            )
            principals = result.tuples().all()

        class _Form(form_cls):  # type: ignore[misc,valid-type]
            principal_id = SelectField(
                "Сотрудник",
                choices=[(str(principal_id), login) for principal_id, login in principals],
            )

        return _Form

    async def insert_model(self, request: Request, data: dict[str, Any]) -> Any:
        role = str(data.get("role") or "")
        try:
            principal_id = UUID(str(data.get("principal_id")))
        except ValueError as exc:
            raise AppError(
                code="validation_error", message="Invalid principal", status_code=400
            ) from exc
        if role not in ADMIN_ROLES:
            raise AppError(code="validation_error", message="Invalid role", status_code=400)
        async with self.session_maker(expire_on_commit=False) as session:
            principal = await session.get(AdminPrincipal, principal_id)
            if principal is None:
                raise AppError(code="not_found", message="Principal not found", status_code=404)
            existing = await session.scalar(
                select(AdminRoleBinding.id).where(
                    AdminRoleBinding.principal_id == principal_id,
                    AdminRoleBinding.role == role,
                )
            )
            if existing is not None:
                raise AppError(
                    code="validation_error", message="Role already assigned", status_code=400
                )
            binding = AdminRoleBinding(
                id=uuid4(), principal_id=principal_id, role=role, created_at=datetime.now(UTC)
            )
            session.add(binding)
            await record_audit(
                session,
                actor_id=session_principal_id(request),
                action="admin.role_assign",
                entity_type="admin_principal",
                entity_id=str(principal_id),
                metadata={"role": role},
                ip=request.client.host if request.client else None,
            )
            await session.commit()
            return binding

    async def delete_model(self, request: Request, pk: Any) -> None:
        try:
            binding_id = UUID(str(pk))
        except ValueError as exc:
            raise AppError(
                code="validation_error", message="Invalid role ID", status_code=400
            ) from exc
        async with self.session_maker(expire_on_commit=False) as session:
            binding = await session.get(AdminRoleBinding, binding_id)
            if binding is None:
                raise AppError(code="not_found", message="Role not found", status_code=404)
            if binding.role == "admin":
                other_admin = await session.scalar(
                    select(AdminRoleBinding.id)
                    .join(AdminPrincipal, AdminPrincipal.id == AdminRoleBinding.principal_id)
                    .where(
                        AdminRoleBinding.role == "admin",
                        AdminRoleBinding.id != binding.id,
                        AdminPrincipal.is_active.is_(True),
                    )
                    .limit(1)
                )
                if other_admin is None:
                    raise AppError(
                        code="last_admin", message="Cannot remove the last admin", status_code=409
                    )
            await record_audit(
                session,
                actor_id=session_principal_id(request),
                action="admin.role_remove",
                entity_type="admin_principal",
                entity_id=str(binding.principal_id),
                metadata={"role": binding.role},
                ip=request.client.host if request.client else None,
            )
            await session.delete(binding)
            await session.commit()


class AdminAuditEventAdmin(ModelView, model=AdminAuditEvent):
    category = "Доступ"
    category_icon = "fa-solid fa-shield-halved"
    name = "Событие аудита"
    name_plural = "Журнал аудита"
    icon = "fa-solid fa-clipboard-list"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        AdminAuditEvent.id,
        AdminAuditEvent.actor_id,
        AdminAuditEvent.action,
        AdminAuditEvent.entity_type,
        AdminAuditEvent.entity_id,
        AdminAuditEvent.ip,
        AdminAuditEvent.created_at,
    ]
    column_labels = {
        AdminAuditEvent.id: "ID",
        AdminAuditEvent.actor_id: "Актор",
        AdminAuditEvent.action: "Действие",
        AdminAuditEvent.entity_type: "Сущность",
        AdminAuditEvent.entity_id: "ID сущности",
        AdminAuditEvent.ip: "IP",
        AdminAuditEvent.created_at: "Когда",
    }
    column_searchable_list = [AdminAuditEvent.action, AdminAuditEvent.entity_type]
    can_create = False
    can_edit = False
    can_delete = False
    page_size = 100


class UserExpertStatusEventAdmin(ModelView, model=UserExpertStatusEvent):
    category = "Пользователи"
    category_icon = "fa-solid fa-user-group"
    name = "История эксперта"
    name_plural = "История экспертов"
    icon = "fa-solid fa-certificate"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        UserExpertStatusEvent.user_id,
        UserExpertStatusEvent.is_expert,
        UserExpertStatusEvent.changed_at,
        UserExpertStatusEvent.changed_by_principal_id,
    ]
    column_labels = {
        UserExpertStatusEvent.user_id: "Пользователь",
        UserExpertStatusEvent.is_expert: "Эксперт",
        UserExpertStatusEvent.changed_at: "Изменено",
        UserExpertStatusEvent.changed_by_principal_id: "Администратор",
    }
    column_formatters = {
        UserExpertStatusEvent.user_id: format_user_id_peek,
    }
    column_default_sort = (UserExpertStatusEvent.changed_at, True)
    column_filters = [
        OperationColumnFilter(UserExpertStatusEvent.user_id, title="ID пользователя"),
        OperationColumnFilter(UserExpertStatusEvent.is_expert, title="Эксперт"),
    ]
    can_create = False
    can_edit = False
    can_delete = False
    page_size = 100


class TravelPlusSubscriptionAdmin(ModelView, model=TravelPlusSubscription):
    category = "Пользователи"
    category_icon = "fa-solid fa-user-group"
    name = "Подписка Travel+"
    name_plural = "Подписки Travel+"
    icon = "fa-solid fa-crown"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        TravelPlusSubscription.user_id,
        TravelPlusSubscription.plan,
        TravelPlusSubscription.status,
        TravelPlusSubscription.starts_at,
        TravelPlusSubscription.ends_at,
        TravelPlusSubscription.source,
        TravelPlusSubscription.created_by_principal_id,
        TravelPlusSubscription.created_at,
    ]
    column_labels = {
        TravelPlusSubscription.user_id: "Пользователь",
        TravelPlusSubscription.plan: "План",
        TravelPlusSubscription.status: "Статус",
        TravelPlusSubscription.starts_at: "Начало",
        TravelPlusSubscription.ends_at: "Окончание",
        TravelPlusSubscription.source: "Источник",
        TravelPlusSubscription.created_by_principal_id: "Администратор",
        TravelPlusSubscription.created_at: "Создано",
    }
    column_formatters = {
        TravelPlusSubscription.user_id: format_user_id_peek,
        TravelPlusSubscription.plan: choice_formatter(
            "plan", {"monthly": "Месяц", "yearly": "Год"}
        ),
        TravelPlusSubscription.status: choice_formatter(
            "status", {"active": "Активна", "canceled": "Отменена", "expired": "Истекла"}
        ),
        TravelPlusSubscription.source: choice_formatter(
            "source", {"admin": "Администратор", "mock_checkout": "Тестовая покупка"}
        ),
    }
    column_formatters_detail = column_formatters
    column_default_sort = (TravelPlusSubscription.created_at, True)
    column_filters = [
        OperationColumnFilter(TravelPlusSubscription.status, title="Статус"),
        OperationColumnFilter(TravelPlusSubscription.plan, title="План"),
        OperationColumnFilter(TravelPlusSubscription.source, title="Источник"),
        OperationColumnFilter(TravelPlusSubscription.user_id, title="ID пользователя"),
    ]
    can_create = False
    can_edit = False
    can_delete = False
    page_size = 50


class RouteAdmin(ModelView, model=Route):
    category = "Маршруты"
    category_icon = "fa-solid fa-route"
    name = "Маршрут"
    name_plural = "Маршруты"
    icon = "fa-solid fa-map-location-dot"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        Route.publication_status,
        Route.name,
        Route.revision_of_route_id,
        Route.owner_user_id,
        Route.source,
        Route.visibility,
        Route.difficulty,
        Route.is_seaside,
        Route.updated_at,
        Route.created_at,
    ]
    column_labels = {
        Route.id: "ID",
        Route.publication_status: "Статус",
        Route.name: "Название",
        Route.revision_of_route_id: "Правка",
        Route.owner_user_id: "Автор",
        Route.source: "Источник",
        Route.visibility: "Видимость",
        Route.lifecycle_status: "Жизненный цикл",
        Route.short_description: "Краткое описание",
        Route.description: "Описание",
        Route.difficulty: "Сложность",
        Route.transport_mode: "Способ передвижения",
        Route.estimated_duration_minutes: "Длительность, мин",
        Route.distance_meters: "Расстояние, м",
        Route.suitable_for_children: "Подходит детям",
        Route.pets_allowed: "Можно с животными",
        Route.is_seaside: "Море",
        Route.accessibility: "Расчёты и проверки",
        Route.updated_at: "Обновлён",
        Route.created_at: "Создан",
    }
    column_formatters = {
        Route.publication_status: format_route_publication_status,
        Route.revision_of_route_id: format_route_revision_link,
        Route.owner_user_id: format_user_fk,
        Route.source: choice_formatter(
            "source",
            {"editorial": "Редакция", "generated": "Сгенерирован", "user_created": "Пользователь"},
        ),
        Route.visibility: choice_formatter(
            "visibility", {"private": "Личный", "unlisted": "По ссылке", "public": "Публичный"}
        ),
        Route.difficulty: choice_formatter(
            "difficulty",
            {
                "easy": "Лёгкий",
                "moderate": "Средний",
                "hard": "Сложный",
                "extreme": "Очень сложный",
            },
        ),
        Route.lifecycle_status: choice_formatter(
            "lifecycle_status",
            {"draft": "Черновик", "active": "Действует", "archived": "В архиве"},
        ),
        Route.transport_mode: choice_formatter(
            "transport_mode",
            {
                "walk": "Пешком",
                "walking": "Пешком",
                "car": "На машине",
                "public": "Общественный транспорт",
                "mixed": "Смешанный",
            },
        ),
    }
    column_formatters_detail = {
        **column_formatters,
        Route.name: format_route_name_with_structure,
        Route.accessibility: format_route_checks,
    }
    column_searchable_list = [Route.name, Route.description]
    column_sortable_list = [
        Route.publication_status,
        Route.updated_at,
        Route.created_at,
        Route.name,
    ]
    column_default_sort = (Route.updated_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(Route.publication_status),
        AllUniqueStringValuesFilter(Route.source),
        AllUniqueStringValuesFilter(Route.visibility),
        BooleanFilter(Route.is_seaside, title="Море"),
        OperationColumnFilter(Route.revision_of_route_id, title="Правка маршрута (ID)"),
        OperationColumnFilter(Route.owner_user_id, title="ID автора"),
    ]
    form_choices = {
        "difficulty": [
            ("easy", "Лёгкий"),
            ("moderate", "Средний"),
            ("hard", "Сложный"),
            ("extreme", "Очень сложный"),
        ]
    }
    form_columns = [
        Route.scenery_score,
        Route.photo_quality_score,
        Route.showcase_cover_url,
        Route.showcase_review_note,
        Route.name,
        Route.short_description,
        Route.description,
        Route.estimated_duration_minutes,
        Route.distance_meters,
        Route.difficulty,
        Route.transport_mode,
        Route.suitable_for_children,
        Route.pets_allowed,
        Route.is_seaside,
        Route.mountain_manual,
        Route.moderator_note,
    ]
    form_args = {
        **FORM_ARGS,
        "mountain_manual": {
            "label": "Горный маршрут",
            "description": (
                "Перед стартом горного маршрута приложение предупреждает. Пусто: "
                "по расчёту (сложность, набор высоты, запас при неточном расчёте)."
            ),
        },
        "moderator_note": {
            "label": "Заметка модератора",
            "description": (
                "Автор увидит этот текст, когда маршрут вернут на доработку. "
                "Сначала сохраните заметку, затем нажмите нужное «Вернуть»."
            ),
            "validators": [Length(max=500)],
        },
    }
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        guard_assessment(data, model, request)
        # Spec 17: a difficulty picked here is the editors' rating; the next
        # recalculation keeps it instead of replacing it with the estimate.
        if "difficulty" not in data:
            return
        level = level_from_legacy(data.get("difficulty"))
        if level is None or level == model.difficulty_level:
            return
        model.difficulty_manual = level
        model.difficulty_manual_by = "editorial"
        model.difficulty_level = level

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.owner_user_id for row in pagination.rows if row.owner_user_id],
        )
        return pagination

    async def get_object_for_details(self, request: Request) -> Any:
        model = await super().get_object_for_details(request)
        if model is not None and model.owner_user_id is not None:
            request.state.user_names = await _preload_user_names(
                self.session_maker,
                [model.owner_user_id],
            )
        return model

    async def _set_publication_status(
        self,
        request: Request,
        *,
        publication_status: str,
        rejection: RejectionReason | None = None,
        mountain: bool | None = None,
    ) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        raw_pks = request.query_params.get("pks", "")
        route_ids: list[UUID] = []
        for raw in raw_pks.split(","):
            with contextlib.suppress(ValueError):
                route_ids.append(UUID(raw.strip()))
        if route_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                routes = list(
                    (await session.scalars(select(Route).where(Route.id.in_(route_ids)))).all()
                )
                now = datetime.now(UTC)
                without_note: list[str] = []
                without_mountain: list[str] = []
                for route in routes:
                    previous = route.publication_status
                    if (
                        publication_status in {"published", "rejected"}
                        and previous != "pending_review"
                    ):
                        continue
                    if publication_status == "published":
                        # A user's route is approved only with the moderator's
                        # «горный или нет» (spec 15, D21); it is kept on the
                        # route people see, the published one for an edit.
                        target = (
                            await session.get(Route, route.revision_of_route_id)
                            if route.revision_of_route_id is not None
                            else route
                        ) or route
                        if mountain is not None:
                            target.mountain_manual = mountain
                            route.mountain_manual = mountain
                        elif route.owner_user_id is not None and target.mountain_manual is None:
                            without_mountain.append(route.name)
                            continue
                    if publication_status == "rejected":
                        # A rejection always tells the author what to fix
                        # (spec 15, D6). This reason is nothing but the
                        # moderator's note, so without one it says nothing.
                        note = clean_route_moderator_note(route.moderator_note)
                        if rejection is not None and rejection.needs_note and note is None:
                            without_note.append(route.name)
                            continue
                        route.rejection_reason = rejection.code if rejection else None
                        route.moderator_note = note
                    elif publication_status == "published":
                        route.rejection_reason = None
                        route.moderator_note = None
                    # An edit of a published route (spec 15, D5): approving
                    # it replaces that route's content; the edit row itself
                    # is never published.
                    revised: Route | None = None
                    if route.revision_of_route_id is not None and publication_status == "published":
                        revised = await apply_route_revision(session, route, now=now)
                    else:
                        route.publication_status = publication_status
                        route.updated_at = now
                    subject = revised or route
                    if revised is None:
                        if publication_status == "published":
                            route.visibility = "public"
                            route.lifecycle_status = "active"
                        elif publication_status == "deleted":
                            route.visibility = "private"
                            route.lifecycle_status = "archived"
                        else:
                            route.visibility = "private"
                            route.lifecycle_status = "draft"
                        if publication_status != "published":
                            # Groups of companions gathering for it are off
                            # (spec 11b D13).
                            await cancel_groups_for_route(session, route.id)
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=(
                            "admin.route_revision_published"
                            if revised is not None
                            else f"admin.route_{publication_status}"
                        ),
                        entity_type="route",
                        entity_id=str(subject.id),
                        ip=request.client.host if request.client else None,
                    )
                    if (
                        previous == "pending_review"
                        and publication_status in {"published", "rejected"}
                        and route.owner_user_id is not None
                    ):
                        notif = await notifications_service.create_route_moderation_notification(
                            session,
                            owner_user_id=route.owner_user_id,
                            # The author's route is the published one,
                            # whichever row the decision was made on.
                            route_id=route.revision_of_route_id or route.id,
                            route_name=subject.name,
                            approved=publication_status == "published",
                            revision=route.revision_of_route_id is not None,
                            reason=route_rejection_text(
                                route.rejection_reason, route.moderator_note
                            ),
                        )
                        await notifications_service.maybe_push_notification(
                            session,
                            get_settings(),
                            user_id=route.owner_user_id,
                            kind=notif.kind,
                            title=notif.title,
                            body=notif.body,
                            target_type="route",
                            target_id=route.revision_of_route_id or route.id,
                        )
                        # The decision and its reason reach every co-author
                        # (spec 11c, D4).
                        authored = route.revision_of_route_id or route.id
                        for coauthor in await coauthor_rows(session, authored):
                            if coauthor.state != "joined":
                                continue
                            await notifications_service.create_route_moderation_notification(
                                session,
                                owner_user_id=coauthor.user_id,
                                route_id=authored,
                                route_name=subject.name,
                                approved=publication_status == "published",
                                revision=route.revision_of_route_id is not None,
                                reason=route_rejection_text(
                                    route.rejection_reason, route.moderator_note
                                ),
                            )
                await session.commit()
                if without_mountain:
                    Flash.error(
                        request,
                        "Не опубликованы, нужно выбрать «горный или нет»: "
                        + ", ".join(without_mountain)
                        + ". Нажмите «Одобрить: горный» или «Одобрить: не горный».",
                    )
                if without_note:
                    Flash.error(
                        request,
                        "Не возвращены авторам, потому что заметка модератора пуста: "
                        + ", ".join(without_note)
                        + ". Заполните заметку в карточке маршрута и повторите.",
                    )
                if publication_status == "published":
                    for owner_id in {
                        route.owner_user_id for route in routes if route.owner_user_id is not None
                    }:
                        await evaluate_achievements(session, owner_id, {"route"})
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="approve_routes",
        label="Одобрить и опубликовать",
        confirmation_message="Опубликовать выбранные маршруты?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def approve_routes(self, request: Request) -> Response:
        return await self._set_publication_status(request, publication_status="published")

    @action(
        name="approve_routes_mountain",
        label="Одобрить: горный",
        confirmation_message=(
            "Опубликовать как горные? Перед стартом приложение предупредит о горном маршруте."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def approve_routes_mountain(self, request: Request) -> Response:
        return await self._set_publication_status(
            request, publication_status="published", mountain=True
        )

    @action(
        name="approve_routes_flat",
        label="Одобрить: не горный",
        confirmation_message="Опубликовать как не горные?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def approve_routes_flat(self, request: Request) -> Response:
        return await self._set_publication_status(
            request, publication_status="published", mountain=False
        )

    async def _reject_with(self, request: Request, code: str) -> Response:
        return await self._set_publication_status(
            request,
            publication_status="rejected",
            rejection=route_rejection_reason(code),
        )

    # One action per reason: sqladmin actions take no input, and a rejection
    # must never go out without telling the author what to fix (spec 15, D6).
    # The moderator's own words go into «Заметка модератора» on the route
    # card beforehand and are sent along with any of these.
    @action(
        name="reject_routes_photos",
        label="Вернуть: фотографии",
        confirmation_message="Вернуть авторам с причиной «фотографии»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_photos(self, request: Request) -> Response:
        return await self._reject_with(request, "photos")

    @action(
        name="reject_routes_stops",
        label="Вернуть: точки и порядок",
        confirmation_message="Вернуть авторам с причиной «точки и порядок»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_stops(self, request: Request) -> Response:
        return await self._reject_with(request, "stops")

    @action(
        name="reject_routes_description",
        label="Вернуть: описание",
        confirmation_message="Вернуть авторам с причиной «описание»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_description(self, request: Request) -> Response:
        return await self._reject_with(request, "description")

    @action(
        name="reject_routes_duplicate",
        label="Вернуть: такой маршрут уже есть",
        confirmation_message="Вернуть авторам с причиной «такой маршрут уже есть»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_duplicate(self, request: Request) -> Response:
        return await self._reject_with(request, "duplicate")

    @action(
        name="reject_routes_publish_as_new",
        label="Вернуть: опубликуйте как новый",
        confirmation_message="Вернуть авторам с причиной «опубликуйте как новый маршрут»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_publish_as_new(self, request: Request) -> Response:
        return await self._reject_with(request, "publish_as_new")

    @action(
        name="reject_routes_rules",
        label="Вернуть: нарушает правила",
        confirmation_message="Вернуть авторам с причиной «нарушает правила»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_rules(self, request: Request) -> Response:
        return await self._reject_with(request, "rules")

    @action(
        name="reject_routes_other",
        label="Вернуть: по заметке модератора",
        confirmation_message=(
            "Вернуть авторам с текстом из заметки модератора? "
            "Маршруты с пустой заметкой возвращены не будут."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_routes_other(self, request: Request) -> Response:
        return await self._reject_with(request, "other")

    @action(
        name="delete_routes",
        label="Удалить",
        confirmation_message="Скрыть и пометить выбранные маршруты удалёнными?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def delete_routes(self, request: Request) -> Response:
        return await self._set_publication_status(request, publication_status="deleted")


class PlaceAdmin(ModelView, model=Place):
    category = "Места"
    category_icon = "fa-solid fa-location-dot"
    name = "Место"
    name_plural = "Места"
    icon = "fa-solid fa-map-pin"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        Place.publication_status,
        Place.name,
        Place.locality_id,
        Place.data_quality_status,
        Place.content_enrichment_status,
        Place.source_name,
        Place.updated_at,
    ]
    column_labels = {
        Place.id: "ID",
        Place.publication_status: "Статус",
        Place.name: "Название",
        Place.locality_id: "Город",
        Place.region_id: "Регион",
        Place.slug: "Slug",
        Place.proposed_slug: "Предложенный slug",
        Place.short_description: "Краткое описание",
        Place.description: "Описание",
        Place.address: "Адрес",
        Place.website_url: "Сайт",
        Place.contact_phone: "Телефон",
        Place.opening_hours_raw: "Часы работы (OSM)",
        Place.elevation_meters: "Высота, м",
        Place.surface: "Покрытие",
        Place.difficulty: "Сложность",
        Place.recommended_visit_minutes: "Время осмотра, мин",
        Place.is_paid: "Платное",
        Place.payment_status: "Оплата",
        Place.price_min_amount: "Цена от, ₽",
        Place.price_max_amount: "Цена до, ₽",
        Place.price_notes: "Заметка о цене",
        Place.price_source: "Цену указал",
        Place.price_checked_at: "Цена проверена",
        Place.price_hint: "Подсказка цены",
        Place.is_suitable_for_children: "Подходит детям",
        Place.is_suitable_for_pets: "Можно с животными",
        Place.temporary_closure_status: "Временное закрытие",
        Place.data_quality_status: "Качество данных",
        Place.content_enrichment_status: "Статус текста",
        Place.merged_into_place_id: "Объединено с",
        Place.source_name: "Источник",
        Place.source_url: "Ссылка на источник",
        Place.updated_at: "Обновлено",
        Place.created_at: "Создано",
    }
    column_formatters = {
        Place.publication_status: format_place_publication_status,
    }
    column_formatters_detail = {
        Place.publication_status: format_place_publication_status,
        Place.price_source: choice_formatter(
            "price_source", {"editor": "Редактор", "import": "Импорт, не проверено"}
        ),
    }
    column_searchable_list = [Place.name, Place.description, Place.address]
    column_sortable_list = [
        Place.publication_status,
        Place.name,
        Place.updated_at,
        Place.created_at,
    ]
    column_default_sort = (Place.updated_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(Place.publication_status),
        AllUniqueStringValuesFilter(Place.data_quality_status),
        AllUniqueStringValuesFilter(Place.content_enrichment_status),
        AllUniqueStringValuesFilter(Place.source_name),
        OperationColumnFilter(Place.locality_id, title="ID города"),
    ]
    form_columns = [
        Place.scenery_score,
        Place.photo_quality_score,
        Place.showcase_cover_url,
        Place.showcase_review_note,
        Place.name,
        Place.short_description,
        Place.description,
        Place.address,
        Place.website_url,
        Place.contact_phone,
        Place.opening_hours_raw,
        Place.difficulty,
        Place.recommended_visit_minutes,
        Place.is_suitable_for_children,
        Place.is_suitable_for_pets,
        Place.temporary_closure_status,
    ]
    form_args = FORM_ARGS

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Request
    ) -> None:
        guard_assessment(data, model, request)

    # Places come from the import pipeline, never hand-created here; deletion
    # would orphan route stops, so archiving is the only removal path.
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def _set_publication_status(
        self,
        request: Request,
        *,
        publication_status: str,
        enforce_gate: bool,
    ) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        raw_pks = request.query_params.get("pks", "")
        place_ids: list[UUID] = []
        for raw in raw_pks.split(","):
            with contextlib.suppress(ValueError):
                place_ids.append(UUID(raw.strip()))
        if place_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                facts = await facts_for_places(session, place_ids) if enforce_gate else {}
                places = list(
                    (await session.scalars(select(Place).where(Place.id.in_(place_ids)))).all()
                )
                now = datetime.now(UTC)
                for place in places:
                    if enforce_gate:
                        place_facts = facts.get(place.id)
                        # Fail closed: a place we could not evaluate is not
                        # publishable, and neither is one with open blockers.
                        if place_facts is None or not is_ready_for_publication(place_facts):
                            blockers = (
                                ", ".join(publication_blockers(place_facts))
                                if place_facts
                                else "не удалось проверить готовность"
                            )
                            await record_audit(
                                session,
                                actor_id=actor_id,
                                action="admin.place_publish_blocked",
                                entity_type="place",
                                entity_id=str(place.id),
                                ip=request.client.host if request.client else None,
                                metadata={"blockers": blockers},
                            )
                            continue
                    place.publication_status = publication_status
                    place.updated_at = now
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=f"admin.place_{publication_status}",
                        entity_type="place",
                        entity_id=str(place.id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="publish_places",
        label="Опубликовать",
        confirmation_message=(
            "Опубликовать выбранные места? Места, не прошедшие проверку готовности, "
            "будут пропущены."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def publish_places(self, request: Request) -> Response:
        return await self._set_publication_status(
            request,
            publication_status="published",
            enforce_gate=True,
        )

    @action(
        name="reject_places",
        label="Отклонить",
        confirmation_message="Отклонить выбранные места?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_places(self, request: Request) -> Response:
        return await self._set_publication_status(
            request,
            publication_status="rejected",
            enforce_gate=False,
        )

    @action(
        name="unpublish_places",
        label="Вернуть в черновики",
        confirmation_message="Снять выбранные места с публикации?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def unpublish_places(self, request: Request) -> Response:
        return await self._set_publication_status(
            request,
            publication_status="draft",
            enforce_gate=False,
        )


class RouteReviewAdmin(ModelView, model=RouteReview):
    category = "Отзывы"
    category_icon = "fa-solid fa-comments"
    name = "Отзыв"
    name_plural = "Отзывы маршрутов"
    icon = "fa-solid fa-comments"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        RouteReview.id,
        RouteReview.status,
        RouteReview.route_id,
        RouteReview.author_user_id,
        RouteReview.rating,
        RouteReview.body,
        RouteReview.created_at,
        RouteReview.updated_at,
    ]
    column_labels = {
        RouteReview.id: "Фото",
        RouteReview.status: "Статус",
        RouteReview.route_id: "Маршрут",
        RouteReview.author_user_id: "Автор",
        RouteReview.rating: "Оценка",
        RouteReview.body: "Текст",
        RouteReview.moderator_note: "Заметка модератора",
        RouteReview.moderated_at: "Модерирован",
        RouteReview.created_at: "Создан",
        RouteReview.updated_at: "Обновлён",
    }
    column_formatters = {
        RouteReview.id: format_review_media_gallery,
        RouteReview.status: format_review_status,
        RouteReview.route_id: format_route_fk,
        RouteReview.author_user_id: format_user_fk,
        RouteReview.body: format_review_body_preview,
    }
    column_formatters_detail = {
        RouteReview.id: format_review_media_gallery,
        RouteReview.status: format_review_status,
        RouteReview.route_id: format_route_fk,
        RouteReview.author_user_id: format_user_fk,
    }
    column_searchable_list = [RouteReview.body]
    column_sortable_list = [
        RouteReview.status,
        RouteReview.rating,
        RouteReview.created_at,
        RouteReview.updated_at,
    ]
    column_default_sort = (RouteReview.created_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(RouteReview.status),
        OperationColumnFilter(RouteReview.route_id, title="ID маршрута"),
        OperationColumnFilter(RouteReview.author_user_id, title="ID автора"),
        OperationColumnFilter(RouteReview.rating, title="Оценка"),
    ]
    form_columns = [
        RouteReview.moderator_note,
    ]
    form_args = {
        "moderator_note": {"label": "Заметка модератора"},
    }
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.author_user_id for row in pagination.rows],
        )
        request.state.route_names = await _preload_route_names(
            self.session_maker,
            [row.route_id for row in pagination.rows],
        )
        request.state.review_media = await _preload_review_media(
            self.session_maker,
            [row.id for row in pagination.rows],
        )
        return pagination

    async def get_object_for_details(self, request: Request) -> Any:
        model = await super().get_object_for_details(request)
        if model is not None:
            request.state.user_names = await _preload_user_names(
                self.session_maker,
                [model.author_user_id],
            )
            request.state.route_names = await _preload_route_names(
                self.session_maker,
                [model.route_id],
            )
            request.state.review_media = await _preload_review_media(
                self.session_maker,
                [model.id],
            )
        return model

    async def _set_status(self, request: Request, *, status_value: str) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        raw_pks = request.query_params.get("pks", "")
        review_ids: list[UUID] = []
        for raw in raw_pks.split(","):
            with contextlib.suppress(ValueError):
                review_ids.append(UUID(raw.strip()))
        if review_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                await review_service.set_review_status(
                    session,
                    review_ids=review_ids,
                    status=status_value,
                )
                for review_id in review_ids:
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=f"admin.review_{status_value}",
                        entity_type="route_review",
                        entity_id=str(review_id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
                if status_value == "published":
                    owners = (
                        await session.scalars(
                            select(RouteReview.author_user_id).where(RouteReview.id.in_(review_ids))
                        )
                    ).all()
                    for owner_id in set(owners):
                        await evaluate_achievements(session, owner_id, {"review"})
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="approve_reviews",
        label="Одобрить и опубликовать",
        confirmation_message="Опубликовать выбранные отзывы?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def approve_reviews(self, request: Request) -> Response:
        return await self._set_status(request, status_value="published")

    @action(
        name="reject_reviews",
        label="Отклонить",
        confirmation_message="Отклонить выбранные отзывы?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_reviews(self, request: Request) -> Response:
        return await self._set_status(request, status_value="rejected")


class PlaceReviewAdmin(ModelView, model=PlaceReview):
    category = "Отзывы"
    category_icon = "fa-solid fa-comments"
    name = "Отзыв локации"
    name_plural = "Отзывы локаций"
    icon = "fa-solid fa-location-dot"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        PlaceReview.id,
        PlaceReview.status,
        PlaceReview.place_id,
        PlaceReview.author_user_id,
        PlaceReview.rating,
        PlaceReview.body,
        PlaceReview.created_at,
    ]
    column_labels = {
        PlaceReview.id: "Фото",
        PlaceReview.status: "Статус",
        PlaceReview.place_id: "Локация",
        PlaceReview.author_user_id: "Автор",
        PlaceReview.rating: "Оценка",
        PlaceReview.body: "Текст",
        PlaceReview.moderator_note: "Заметка модератора",
        PlaceReview.moderated_at: "Модерирован",
        PlaceReview.created_at: "Создан",
    }
    column_formatters = {
        PlaceReview.id: format_review_media_gallery,
        PlaceReview.status: format_review_status,
        PlaceReview.place_id: format_place_fk,
        PlaceReview.author_user_id: format_user_fk,
        PlaceReview.body: format_review_body_preview,
    }
    column_formatters_detail = column_formatters
    column_searchable_list = [PlaceReview.body]
    column_sortable_list = [
        PlaceReview.status,
        PlaceReview.rating,
        PlaceReview.created_at,
    ]
    column_default_sort = (PlaceReview.created_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(PlaceReview.status),
        OperationColumnFilter(PlaceReview.place_id, title="ID локации"),
        OperationColumnFilter(PlaceReview.author_user_id, title="ID автора"),
        OperationColumnFilter(PlaceReview.rating, title="Оценка"),
    ]
    form_columns = [PlaceReview.moderator_note]
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.author_user_id for row in pagination.rows],
        )
        request.state.place_names = await _preload_place_names(
            self.session_maker,
            [row.place_id for row in pagination.rows],
        )
        request.state.review_media = await _preload_review_media(
            self.session_maker,
            [row.id for row in pagination.rows],
            entity_type="place_review",
        )
        return pagination

    async def get_object_for_details(self, request: Request) -> Any:
        model = await super().get_object_for_details(request)
        if model is not None:
            request.state.user_names = await _preload_user_names(
                self.session_maker,
                [model.author_user_id],
            )
            request.state.place_names = await _preload_place_names(
                self.session_maker,
                [model.place_id],
            )
            request.state.review_media = await _preload_review_media(
                self.session_maker,
                [model.id],
                entity_type="place_review",
            )
        return model

    async def _set_status(self, request: Request, *, status_value: str) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        review_ids: list[UUID] = []
        for raw in request.query_params.get("pks", "").split(","):
            with contextlib.suppress(ValueError):
                review_ids.append(UUID(raw.strip()))
        if review_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                await place_review_service.set_review_status(
                    session,
                    review_ids=review_ids,
                    status=status_value,
                )
                for review_id in review_ids:
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=f"admin.place_review_{status_value}",
                        entity_type="place_review",
                        entity_id=str(review_id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
                if status_value == "published":
                    owners = (
                        await session.scalars(
                            select(PlaceReview.author_user_id).where(PlaceReview.id.in_(review_ids))
                        )
                    ).all()
                    for owner_id in set(owners):
                        await evaluate_achievements(session, owner_id, {"review"})
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="approve_place_reviews",
        label="Одобрить и опубликовать",
        confirmation_message="Опубликовать выбранные отзывы локаций?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def approve_reviews(self, request: Request) -> Response:
        return await self._set_status(request, status_value="published")

    @action(
        name="reject_place_reviews",
        label="Отклонить",
        confirmation_message="Отклонить выбранные отзывы локаций?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_reviews(self, request: Request) -> Response:
        return await self._set_status(request, status_value="rejected")


# ---------------------------------------------------------------------------
# Achievements, executions, recommendations, geography, notifications & media.
#
# These tables previously had no interface at all, so answering "why is this
# user's deck empty" or "what did this traveller actually finish" meant opening
# psql. Anything the app derives (executions, deck rows, feedback, device
# tokens) is read-only here: editing it by hand would desynchronise awarded
# points, ranks and idempotency guards.
# ---------------------------------------------------------------------------


class AchievementAdmin(ModelView, model=Achievement):
    category = "Достижения"
    category_icon = "fa-solid fa-trophy"
    name = "Достижение"
    name_plural = "Достижения"
    icon = "fa-solid fa-medal"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        Achievement.sort_order,
        Achievement.title,
        Achievement.slug,
        Achievement.icon_slug,
        Achievement.description,
        Achievement.how_to_earn,
    ]
    column_labels = {
        Achievement.sort_order: "Порядок",
        Achievement.title: "Название",
        Achievement.slug: "Slug",
        Achievement.icon_slug: "Иконка",
        Achievement.description: "Описание",
        Achievement.how_to_earn: "Как получить",
    }
    form_columns = [
        Achievement.title,
        Achievement.description,
        Achievement.how_to_earn,
        Achievement.icon_slug,
        Achievement.sort_order,
    ]
    column_searchable_list = [Achievement.title, Achievement.slug]
    column_sortable_list = [Achievement.sort_order, Achievement.title]
    column_default_sort = (Achievement.sort_order, False)
    can_create = False
    can_delete = False
    can_export = False
    page_size = 50


class AchievementActionAdmin(ModelView, model=AchievementAdminAction):
    category = "Достижения"
    name = "Ручное действие"
    name_plural = "Журнал ручных действий"
    column_list = [
        AchievementAdminAction.user_id,
        AchievementAdminAction.achievement_id,
        AchievementAdminAction.action,
        AchievementAdminAction.reason,
        AchievementAdminAction.admin_id,
        AchievementAdminAction.created_at,
    ]
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_labels = {
        AchievementAdminAction.user_id: "Пользователь",
        AchievementAdminAction.achievement_id: "Достижение",
        AchievementAdminAction.action: "Действие",
        AchievementAdminAction.reason: "Причина",
        AchievementAdminAction.admin_id: "Администратор",
        AchievementAdminAction.created_at: "Когда",
    }
    column_formatters = {
        AchievementAdminAction.user_id: format_user_fk,
        AchievementAdminAction.action: choice_formatter(
            "action", {"grant": "Выдано", "revoke": "Отозвано"}
        ),
    }
    column_formatters_detail = column_formatters
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False


class UserAchievementAdmin(ModelView, model=UserAchievement):
    category = "Достижения"
    category_icon = "fa-solid fa-trophy"
    name = "Выданное достижение"
    name_plural = "Выданные достижения"
    icon = "fa-solid fa-award"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        UserAchievement.user_id,
        UserAchievement.achievement_id,
        UserAchievement.unlocked_at,
        UserAchievement.source,
        UserAchievement.reason,
    ]
    column_labels = {
        UserAchievement.user_id: "Пользователь",
        UserAchievement.achievement_id: "Достижение",
        UserAchievement.unlocked_at: "Получено",
        UserAchievement.source: "Источник",
        UserAchievement.reason: "Причина",
    }
    column_formatters = {
        UserAchievement.user_id: format_user_fk,
        UserAchievement.source: choice_formatter(
            "source", {"rule": "По правилу", "backfill": "Пересчёт истории", "operator": "Оператор"}
        ),
    }
    column_formatters_detail = column_formatters
    column_sortable_list = [UserAchievement.unlocked_at]
    column_default_sort = (UserAchievement.unlocked_at, True)
    column_filters = [OperationColumnFilter(UserAchievement.user_id, title="ID пользователя")]
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False
    page_size = 50


class RouteExecutionAdmin(ModelView, model=RouteExecution):
    category = "Маршруты"
    category_icon = "fa-solid fa-route"
    name = "Прохождение"
    name_plural = "Прохождения"
    icon = "fa-solid fa-person-hiking"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        RouteExecution.user_id,
        RouteExecution.route_name,
        RouteExecution.status,
        RouteExecution.awarded_points,
        RouteExecution.points_status,
        RouteExecution.started_at,
        RouteExecution.completed_at,
    ]
    column_labels = {
        RouteExecution.points_status: "Очки",
        RouteExecution.points_reason: "Причина статуса очков",
        RouteExecution.computed_points: "Рассчитано тп",
        RouteExecution.user_id: "Пользователь",
        RouteExecution.route_id: "Маршрут",
        RouteExecution.route_name: "Название маршрута",
        RouteExecution.status: "Статус",
        RouteExecution.awarded_points: "Начислено тп",
        RouteExecution.started_at: "Начато",
        RouteExecution.completed_at: "Завершено",
        RouteExecution.cancelled_at: "Отменено",
    }
    column_formatters = {
        RouteExecution.user_id: format_user_fk,
        RouteExecution.route_id: format_route_fk,
        RouteExecution.points_status: format_points_status,
        RouteExecution.status: choice_formatter(
            "status",
            {
                "active": "В пути",
                "paused": "На паузе",
                "completed": "Завершено",
                "cancelled": "Отменено",
            },
        ),
    }
    column_formatters_detail = column_formatters
    column_sortable_list = [RouteExecution.started_at, RouteExecution.status]
    column_default_sort = (RouteExecution.started_at, True)
    column_filters = [
        OperationColumnFilter(RouteExecution.user_id, title="ID пользователя"),
        OperationColumnFilter(RouteExecution.status, title="Статус"),
    ]
    # Editing a finished run by hand would desync awarded points and ranks.
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False
    page_size = 50


class RouteExecutionStopAdmin(ModelView, model=RouteExecutionStop):
    category = "Маршруты"
    category_icon = "fa-solid fa-route"
    name = "Остановка прохождения"
    name_plural = "Остановки прохождений"
    icon = "fa-solid fa-flag-checkered"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        RouteExecutionStop.execution_id,
        RouteExecutionStop.position,
        RouteExecutionStop.place_name,
        RouteExecutionStop.is_optional,
        RouteExecutionStop.completed_at,
    ]
    column_labels = {
        RouteExecutionStop.execution_id: "Прохождение",
        RouteExecutionStop.position: "№",
        RouteExecutionStop.place_name: "Место",
        RouteExecutionStop.is_optional: "Необязательная",
        RouteExecutionStop.completed_at: "Отмечена",
    }
    column_sortable_list = [RouteExecutionStop.position]
    column_filters = [
        OperationColumnFilter(RouteExecutionStop.execution_id, title="ID прохождения")
    ]
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False
    page_size = 50


class RecommendationDeckItemAdmin(ModelView, model=RouteRecommendationDeckItem):
    category = "Рекомендации"
    category_icon = "fa-solid fa-wand-magic-sparkles"
    name = "Карточка колоды"
    name_plural = "Колоды рекомендаций"
    icon = "fa-solid fa-layer-group"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        RouteRecommendationDeckItem.deck_date,
        RouteRecommendationDeckItem.user_id,
        RouteRecommendationDeckItem.rank,
        RouteRecommendationDeckItem.route_id,
        RouteRecommendationDeckItem.score,
        RouteRecommendationDeckItem.explanation_code,
        RouteRecommendationDeckItem.exploration,
    ]
    column_labels = {
        RouteRecommendationDeckItem.deck_date: "Дата колоды",
        RouteRecommendationDeckItem.user_id: "Пользователь",
        RouteRecommendationDeckItem.rank: "Позиция",
        RouteRecommendationDeckItem.route_id: "Маршрут",
        RouteRecommendationDeckItem.score: "Оценка",
        RouteRecommendationDeckItem.explanation_code: "Причина",
        RouteRecommendationDeckItem.exploration: "Исследование",
        RouteRecommendationDeckItem.ranker_version: "Версия ранкера",
    }
    column_formatters = {
        RouteRecommendationDeckItem.user_id: format_user_fk,
        RouteRecommendationDeckItem.route_id: format_route_fk,
        RouteRecommendationDeckItem.explanation_code: choice_formatter(
            "explanation_code",
            {
                "matches_interest": "По интересам",
                "nearby_exploration": "Новые места рядом",
                "fresh_route": "Новый маршрут",
                "popular_route": "Популярный маршрут",
                "cold_start": "Начальная подборка",
                "catalog_fallback": "Из каталога",
            },
        ),
    }
    column_formatters_detail = column_formatters
    column_sortable_list = [
        RouteRecommendationDeckItem.deck_date,
        RouteRecommendationDeckItem.rank,
    ]
    column_default_sort = (RouteRecommendationDeckItem.deck_date, True)
    column_filters = [
        OperationColumnFilter(RouteRecommendationDeckItem.user_id, title="ID пользователя")
    ]
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False
    page_size = 50


class RecommendationFeedbackAdmin(ModelView, model=RouteRecommendationFeedback):
    category = "Рекомендации"
    category_icon = "fa-solid fa-wand-magic-sparkles"
    name = "Реакция"
    name_plural = "Реакции на рекомендации"
    icon = "fa-solid fa-thumbs-down"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        RouteRecommendationFeedback.created_at,
        RouteRecommendationFeedback.user_id,
        RouteRecommendationFeedback.route_id,
        RouteRecommendationFeedback.action,
        RouteRecommendationFeedback.deck_date,
    ]
    column_labels = {
        RouteRecommendationFeedback.created_at: "Когда",
        RouteRecommendationFeedback.user_id: "Пользователь",
        RouteRecommendationFeedback.route_id: "Маршрут",
        RouteRecommendationFeedback.action: "Действие",
        RouteRecommendationFeedback.deck_date: "Дата колоды",
    }
    column_formatters = {
        RouteRecommendationFeedback.user_id: format_user_fk,
        RouteRecommendationFeedback.route_id: format_route_fk,
        RouteRecommendationFeedback.action: choice_formatter("action", {"skip": "Пропущено"}),
    }
    column_formatters_detail = column_formatters
    column_sortable_list = [RouteRecommendationFeedback.created_at]
    column_default_sort = (RouteRecommendationFeedback.created_at, True)
    column_filters = [
        OperationColumnFilter(RouteRecommendationFeedback.user_id, title="ID пользователя")
    ]
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False
    page_size = 50


class CountryAdmin(ModelView, model=Country):
    category = "География"
    category_icon = "fa-solid fa-earth-europe"
    name = "Страна"
    name_plural = "Страны"
    icon = "fa-solid fa-flag"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [Country.name, Country.code, Country.slug, Country.status]
    column_labels = {
        Country.name: "Название",
        Country.code: "Код",
        Country.slug: "Slug",
        Country.status: "Статус",
        Country.timezone: "Часовой пояс",
    }
    column_formatters = {
        Country.status: choice_formatter("status", {"active": "Активна", "inactive": "Выключена"})
    }
    column_formatters_detail = column_formatters
    form_columns = [Country.name, Country.status, Country.timezone]
    column_searchable_list = [Country.name]
    can_create = False
    can_delete = False
    can_export = False
    page_size = 50


class RegionAdmin(ModelView, model=Region):
    category = "География"
    category_icon = "fa-solid fa-earth-europe"
    name = "Регион"
    name_plural = "Регионы"
    icon = "fa-solid fa-map"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [Region.name, Region.slug, Region.status, Region.timezone]
    column_labels = {
        Region.name: "Название",
        Region.slug: "Slug",
        Region.status: "Статус",
        Region.timezone: "Часовой пояс",
    }
    column_formatters = {
        Region.status: choice_formatter("status", {"active": "Активен", "inactive": "Выключен"})
    }
    column_formatters_detail = column_formatters
    form_columns = [Region.name, Region.status, Region.timezone]
    column_searchable_list = [Region.name]
    can_create = False
    can_delete = False
    can_export = False
    page_size = 50


class LocalityAdmin(ModelView, model=Locality):
    category = "География"
    category_icon = "fa-solid fa-earth-europe"
    name = "Населённый пункт"
    name_plural = "Населённые пункты"
    icon = "fa-solid fa-city"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [Locality.name, Locality.slug, Locality.type, Locality.status]
    column_labels = {
        Locality.name: "Название",
        Locality.slug: "Slug",
        Locality.type: "Тип",
        Locality.status: "Статус",
    }
    column_formatters = {
        Locality.status: choice_formatter("status", {"active": "Активен", "inactive": "Выключен"})
    }
    column_formatters_detail = column_formatters
    form_columns = [Locality.name, Locality.type, Locality.status]
    column_searchable_list = [Locality.name]
    column_sortable_list = [Locality.name]
    can_create = False
    can_delete = False
    can_export = False
    page_size = 50


class CategoryAdmin(ModelView, model=Category):
    category = "Места"
    category_icon = "fa-solid fa-location-dot"
    name = "Категория"
    name_plural = "Категории мест"
    icon = "fa-solid fa-tags"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        Category.sort_order,
        Category.name,
        Category.code,
        Category.slug,
        Category.status,
        Category.is_paid_experience,
    ]
    column_labels = {
        Category.sort_order: "Порядок",
        Category.name: "Название",
        Category.code: "Код",
        Category.slug: "Slug",
        Category.status: "Статус",
        Category.description: "Описание",
        Category.icon_key: "Иконка",
        Category.is_paid_experience: "Платное впечатление",
    }
    column_formatters = {
        Category.status: choice_formatter("status", {"active": "Активна", "inactive": "Выключена"})
    }
    column_formatters_detail = column_formatters
    form_columns = [
        Category.name,
        Category.description,
        Category.icon_key,
        Category.sort_order,
        Category.status,
        Category.is_paid_experience,
    ]
    column_searchable_list = [Category.name]
    column_default_sort = (Category.sort_order, False)
    can_create = False
    can_delete = False
    can_export = False
    page_size = 50


class RoadEventAdmin(ModelView, model=RoadEvent):
    category = "География"
    category_icon = "fa-solid fa-earth-europe"
    name = "Дорожное событие"
    name_plural = "Дорожные события"
    icon = "fa-solid fa-triangle-exclamation"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        RoadEvent.title,
        RoadEvent.status,
        RoadEvent.event_kind,
        RoadEvent.starts_at,
        RoadEvent.ends_at,
    ]
    column_labels = {
        RoadEvent.title: "Заголовок",
        RoadEvent.description: "Описание",
        RoadEvent.status: "Статус",
        RoadEvent.event_kind: "Тип",
        RoadEvent.starts_at: "Начало",
        RoadEvent.ends_at: "Окончание",
        RoadEvent.affects_transport: "Влияет на транспорт",
        RoadEvent.source_url: "Источник",
    }
    column_formatters = {
        RoadEvent.status: choice_formatter(
            "status", {"active": "Действует", "scheduled": "Запланировано", "resolved": "Завершено"}
        ),
        RoadEvent.event_kind: choice_formatter(
            "event_kind",
            {
                "closure": "Перекрытие",
                "restriction": "Ограничение",
                "congestion": "Затор",
                "other": "Другое",
            },
        ),
    }
    column_formatters_detail = column_formatters
    form_choices = {
        "status": [
            ("active", "Действует"),
            ("scheduled", "Запланировано"),
            ("resolved", "Завершено"),
        ],
        "event_kind": [
            ("closure", "Перекрытие"),
            ("restriction", "Ограничение"),
            ("congestion", "Затор"),
            ("other", "Другое"),
        ],
    }
    form_columns = [
        RoadEvent.title,
        RoadEvent.description,
        RoadEvent.status,
        RoadEvent.event_kind,
        RoadEvent.starts_at,
        RoadEvent.ends_at,
        RoadEvent.affects_transport,
    ]
    column_searchable_list = [RoadEvent.title]
    column_sortable_list = [RoadEvent.starts_at, RoadEvent.status]
    column_default_sort = (RoadEvent.starts_at, True)
    can_export = False
    page_size = 50


class NotificationAdmin(ModelView, model=Notification):
    category = "Уведомления"
    category_icon = "fa-solid fa-bell"
    name = "Уведомление"
    name_plural = "Уведомления"
    icon = "fa-solid fa-envelope"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        Notification.created_at,
        Notification.user_id,
        Notification.kind,
        Notification.title,
        Notification.is_read,
    ]
    column_labels = {
        Notification.created_at: "Когда",
        Notification.user_id: "Пользователь",
        Notification.kind: "Тип",
        Notification.title: "Заголовок",
        Notification.body: "Текст",
        Notification.is_read: "Прочитано",
    }
    column_formatters = {
        Notification.user_id: format_user_fk,
        Notification.kind: choice_formatter(
            "kind",
            {
                "route_review": "Маршрут на проверке",
                "route_published": "Маршрут опубликован",
                "route_rejected": "Маршрут отклонён",
                "review_published": "Отзыв опубликован",
                "review_rejected": "Отзыв отклонён",
                "profile_like": "Отметка профиля",
                "achievement_unlocked": "Достижение получено",
                "support_reply": "Ответ поддержки",
                "review_reply": "Ответ на отзыв",
                "expert_granted": "Статус эксперта выдан",
                "expert_revoked": "Статус эксперта отозван",
                "article_published": "Статья опубликована",
                "article_rejected": "Статья отклонена",
                "article_comment": "Комментарий к статье",
                "article_about_your_route": "Статья о маршруте",
                "antifraud_flagged": "Отметка антифрода",
                "antifraud_blocked": "Блокировка антифрода",
                "antifraud_points_decision": "Решение по очкам",
            },
        ),
    }
    column_formatters_detail = column_formatters
    column_sortable_list = [Notification.created_at]
    column_default_sort = (Notification.created_at, True)
    column_filters = [OperationColumnFilter(Notification.user_id, title="ID пользователя")]
    can_create = False
    can_edit = False
    can_export = False
    page_size = 50


class DeviceTokenAdmin(ModelView, model=DeviceToken):
    category = "Уведомления"
    category_icon = "fa-solid fa-bell"
    name = "Токен устройства"
    name_plural = "Токены устройств"
    icon = "fa-solid fa-mobile-screen"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        DeviceToken.user_id,
        DeviceToken.platform,
        DeviceToken.token,
        DeviceToken.updated_at,
    ]
    column_labels = {
        DeviceToken.user_id: "Пользователь",
        DeviceToken.platform: "Платформа",
        DeviceToken.token: "Токен",
        DeviceToken.updated_at: "Обновлён",
    }
    # A push token is a credential: show only enough to match a device.
    column_formatters = {
        DeviceToken.user_id: format_user_fk,
        DeviceToken.token: format_masked_token,
    }
    column_details_exclude_list = [DeviceToken.token]
    column_sortable_list = [DeviceToken.updated_at]
    column_default_sort = (DeviceToken.updated_at, True)
    column_filters = [OperationColumnFilter(DeviceToken.user_id, title="ID пользователя")]
    can_create = False
    can_edit = False
    can_export = False
    page_size = 50


class PlaceImageAdmin(ModelView, model=PlaceImage):
    category = "Места"
    category_icon = "fa-solid fa-map-location-dot"
    name = "Фото места"
    name_plural = "Фото мест"
    icon = "fa-solid fa-image"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        PlaceImage.place_id,
        PlaceImage.sort_order,
        PlaceImage.is_cover,
        PlaceImage.status,
        PlaceImage.author,
        PlaceImage.license,
    ]
    column_labels = {
        PlaceImage.place_id: "Место",
        PlaceImage.sort_order: "Порядок",
        PlaceImage.is_cover: "Обложка",
        PlaceImage.status: "Статус",
        PlaceImage.author: "Автор",
        PlaceImage.license: "Лицензия",
        PlaceImage.alt_text: "Alt-текст",
    }
    column_formatters = {
        PlaceImage.place_id: format_place_fk,
        PlaceImage.status: choice_formatter(
            "status", {"active": "Активно", "archived": "В архиве"}
        ),
    }
    column_formatters_detail = column_formatters
    form_columns = [
        PlaceImage.alt_text,
        PlaceImage.sort_order,
        PlaceImage.is_cover,
        PlaceImage.status,
    ]
    column_filters = [OperationColumnFilter(PlaceImage.place_id, title="ID места")]
    can_create = False
    can_export = False
    page_size = 50


# (key, human label) — deliberately excludes AIProvider.OLLAMA: it's a valid
# config enum value but ai_factory.get_ai_planning_provider() has no adapter
# for it yet, so offering it here would let an admin switch the chat to a
# provider that immediately fails every turn.
_SELECTABLE_AI_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("mock", "Mock — заглушка без реального ИИ (dev/test)"),
    ("lmstudio", "LM Studio — локальная модель (домашний хаб)"),
    ("gemini", "Gemini API — облако (Google)"),
    ("deepseek", "DeepSeek API — облако (дешевле Gemini)"),
)


class CompanyDetailsAdmin(ModelView, model=CompanyDetails):
    """Singleton row shown on the mobile "О приложении" screen.

    ``can_create``/``can_delete`` off — there is exactly one row (id=1,
    seeded by migration); the mobile side reads it via the public
    ``GET /api/v1/company-details`` endpoint and caches it on-device.
    """

    category = ADMIN_APP_SETTINGS_CATEGORY
    category_icon = ADMIN_APP_SETTINGS_ICON
    name = "Реквизиты компании"
    name_plural = "Реквизиты компании"
    icon = "fa-solid fa-building"
    column_list = [
        CompanyDetails.brand_name,
        CompanyDetails.legal_name,
        CompanyDetails.phone,
        CompanyDetails.email,
        CompanyDetails.updated_at,
    ]
    column_labels = {
        CompanyDetails.legal_name: "Юр. название",
        CompanyDetails.brand_name: "Бренд",
        CompanyDetails.inn: "ИНН",
        CompanyDetails.ogrn: "ОГРН",
        CompanyDetails.address: "Адрес",
        CompanyDetails.email: "Email",
        CompanyDetails.phone: "Телефон",
        CompanyDetails.telegram: "Telegram",
        CompanyDetails.working_hours: "Часы работы",
        CompanyDetails.updated_at: "Обновлено",
    }
    form_columns = [
        CompanyDetails.legal_name,
        CompanyDetails.brand_name,
        CompanyDetails.inn,
        CompanyDetails.ogrn,
        CompanyDetails.address,
        CompanyDetails.email,
        CompanyDetails.phone,
        CompanyDetails.telegram,
        CompanyDetails.working_hours,
    ]
    can_create = False
    can_delete = False
    can_export = False

    async def on_model_change(
        self, data: dict[str, Any], model: Any, is_created: bool, request: Any
    ) -> None:
        data["updated_at"] = datetime.now(UTC)


class RuntimeConfigAdmin(BaseView):
    """Runtime-configurable switches that override static env config on read.

    Workstream B/E: the AI provider toggle needed a place to live that
    doesn't require a redeploy — see
    ``tourism_backend.modules.runtime_config`` for the read/write service
    and ``docs/ai-dual-provider-content-backlog-2026-08-31.md`` for why.
    Gated to the ``admin`` role, not ``ops``: a wrong provider here breaks
    the AI chat for every user until corrected.
    """

    name = "AI-провайдер"
    category = ADMIN_APP_SETTINGS_CATEGORY
    category_icon = ADMIN_APP_SETTINGS_ICON
    icon = "fa-solid fa-robot"

    # add_base_view() (unlike add_model_view()) never wires this — BaseView
    # has no bound model for SQLAdmin to infer a session from — so
    # register_views() sets it manually after admin.add_view(...). Typed
    # Any: sqladmin's SESSION_MAKER alias lives in a private (_types) module.
    session_maker: ClassVar[Any]

    def is_accessible(self, request: Request) -> bool:
        return require_permission(request, "settings.read")

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/config/ai-provider", methods=["GET"], identity="config-ai-provider")
    async def show(self, request: Request) -> Response:
        if not require_permission(request, "settings.read"):
            Flash.error(request, "Недостаточно прав.")
            return RedirectResponse(request.url_for("admin:index"), status_code=303)
        settings: Settings = request.app.state.settings
        async with self.session_maker(expire_on_commit=False) as session:
            override = await get_runtime_setting(session, AI_PROVIDER_KEY)
        return await self.templates.TemplateResponse(
            request,
            "sqladmin/runtime_config.html",
            context=self._context(settings, override),
        )

    @expose("/config/ai-provider/save", methods=["POST"])
    async def save(self, request: Request) -> Response:
        redirect_url = request.url_for("admin:view-config-ai-provider")
        if not require_permission(request, "settings.write"):
            Flash.error(request, "Недостаточно прав.")
            return RedirectResponse(redirect_url, status_code=303)

        form = await request.form()
        value = str(form.get("ai_provider") or "").strip()
        allowed = {key for key, _label in _SELECTABLE_AI_PROVIDERS}
        if value not in allowed:
            Flash.error(request, "Недопустимое значение провайдера ИИ.")
            return RedirectResponse(redirect_url, status_code=303)

        actor_id = session_principal_id(request)
        async with self.session_maker(expire_on_commit=False) as session:
            await set_runtime_setting(
                session,
                key=AI_PROVIDER_KEY,
                value=value,
                updated_by_principal_id=actor_id,
            )
            await record_audit(
                session,
                actor_id=actor_id,
                action="runtime_config.ai_provider.update",
                entity_type="runtime_setting",
                entity_id=AI_PROVIDER_KEY,
                metadata={"value": value},
                ip=request.client.host if request.client else None,
                commit=True,
            )
        Flash.success(
            request,
            f"Провайдер ИИ переключён на «{dict(_SELECTABLE_AI_PROVIDERS)[value]}». "
            "Подхватится на следующем ходу чата, "
            "без перезапуска бэкенда.",
        )
        return RedirectResponse(redirect_url, status_code=303)

    def _context(self, settings: Settings, override: str | None) -> dict[str, Any]:
        return {
            "env_default": settings.ai_provider.value,
            "override": override,
            "effective": override or settings.ai_provider.value,
            "providers": _SELECTABLE_AI_PROVIDERS,
            "gemini_key_configured": bool(
                settings.gemini_api_key and settings.gemini_api_key.get_secret_value().strip()
            ),
            "lmstudio_configured": bool(settings.lm_studio_base_url and settings.lm_studio_model),
            "deepseek_key_configured": bool(
                settings.deepseek_api_key and settings.deepseek_api_key.get_secret_value().strip()
            ),
        }


class SmsConfigAdmin(BaseView):
    """Hot SMS kill switch plus the validated OTP message presentation."""

    name = "SMS и OTP"
    category = ADMIN_APP_SETTINGS_CATEGORY
    category_icon = ADMIN_APP_SETTINGS_ICON
    icon = "fa-solid fa-comment-sms"
    session_maker: ClassVar[Any]

    def is_accessible(self, request: Request) -> bool:
        return require_permission(request, "settings.read")

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/config/sms", methods=["GET"], identity="config-sms")
    async def show(self, request: Request) -> Response:
        if not require_permission(request, "settings.read"):
            Flash.error(request, "Недостаточно прав.")
            return RedirectResponse(request.url_for("admin:index"), status_code=303)
        settings: Settings = request.app.state.settings
        async with self.session_maker(expire_on_commit=False) as session:
            provider = await get_runtime_setting(session, SMS_PROVIDER_KEY)
            template = await get_runtime_setting(session, SMS_TEMPLATE_KEY)
            sender = await get_runtime_setting(session, SMS_SENDER_KEY)
        return await self.templates.TemplateResponse(
            request,
            "sqladmin/sms_config.html",
            context={
                "provider": provider or settings.sms_provider,
                "env_provider": settings.sms_provider,
                "template": template or settings.sms_otp_template,
                "sender": sender or settings.sms_sender,
                "smsaero_configured": bool(
                    settings.smsaero_email
                    and settings.smsaero_api_key
                    and settings.smsaero_api_key.get_secret_value().strip()
                ),
            },
        )

    @expose("/config/sms/save", methods=["POST"])
    async def save(self, request: Request) -> Response:
        redirect_url = request.url_for("admin:view-config-sms")
        if not require_permission(request, "settings.write"):
            Flash.error(request, "Недостаточно прав.")
            return RedirectResponse(redirect_url, status_code=303)
        settings: Settings = request.app.state.settings
        form = await request.form()
        provider = str(form.get("sms_provider") or "").strip()
        if provider not in {"stub", "smsaero"}:
            Flash.error(request, "Недопустимый SMS-провайдер.")
            return RedirectResponse(redirect_url, status_code=303)
        if provider == "smsaero" and not (
            settings.smsaero_email
            and settings.smsaero_api_key
            and settings.smsaero_api_key.get_secret_value().strip()
        ):
            Flash.error(request, "Сначала задайте SMSAERO_EMAIL и SMSAERO_API_KEY.")
            return RedirectResponse(redirect_url, status_code=303)
        try:
            template = validate_sms_template(str(form.get("sms_template") or ""))
            sender = validate_sms_sender(str(form.get("sms_sender") or ""))
        except ValueError as exc:
            Flash.error(request, str(exc))
            return RedirectResponse(redirect_url, status_code=303)

        actor_id = session_principal_id(request)
        async with self.session_maker(expire_on_commit=False) as session:
            for key, value in (
                (SMS_PROVIDER_KEY, provider),
                (SMS_TEMPLATE_KEY, template),
                (SMS_SENDER_KEY, sender),
            ):
                await set_runtime_setting(
                    session,
                    key=key,
                    value=value,
                    updated_by_principal_id=actor_id,
                    commit=False,
                )
            await record_audit(
                session,
                actor_id=actor_id,
                action="runtime_config.sms.update",
                entity_type="runtime_setting",
                entity_id=SMS_PROVIDER_KEY,
                metadata={"provider": provider, "sender": sender},
                ip=request.client.host if request.client else None,
                commit=True,
            )
        Flash.success(request, "Настройки SMS сохранены и применятся к следующей отправке.")
        return RedirectResponse(redirect_url, status_code=303)


class MediaAttachmentAdmin(ModelView, model=MediaAttachment):
    category = "Медиа"
    category_icon = "fa-solid fa-photo-film"
    name = "Вложение"
    name_plural = "Вложения"
    icon = "fa-solid fa-paperclip"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        MediaAttachment.entity_type,
        MediaAttachment.entity_id,
        MediaAttachment.role,
        MediaAttachment.status,
        MediaAttachment.byte_size,
        MediaAttachment.sort_order,
    ]
    column_labels = {
        MediaAttachment.entity_type: "Тип сущности",
        MediaAttachment.entity_id: "ID сущности",
        MediaAttachment.role: "Роль",
        MediaAttachment.status: "Статус",
        MediaAttachment.byte_size: "Размер",
        MediaAttachment.sort_order: "Порядок",
        MediaAttachment.public_path: "Путь",
    }
    column_formatters = {
        MediaAttachment.entity_type: choice_formatter(
            "entity_type",
            {
                "user": "Пользователь",
                "place": "Место",
                "route": "Маршрут",
                "review": "Отзыв о маршруте",
                "place_review": "Отзыв о месте",
                "support_ticket": "Обращение в поддержку",
                "article": "Статья",
            },
        ),
        MediaAttachment.role: choice_formatter(
            "role", {"avatar": "Аватар", "cover": "Обложка", "gallery": "Галерея"}
        ),
        MediaAttachment.status: choice_formatter(
            "status", {"active": "Активно", "archived": "В архиве"}
        ),
    }
    column_formatters_detail = column_formatters
    column_sortable_list = [MediaAttachment.byte_size]
    column_filters = [OperationColumnFilter(MediaAttachment.entity_id, title="ID сущности")]
    form_columns = [MediaAttachment.status, MediaAttachment.sort_order, MediaAttachment.alt_text]
    can_create = False
    can_export = False
    page_size = 50


class ArticleAdmin(ModelView, model=Article):
    category = "Контент"
    category_icon = "fa-solid fa-newspaper"
    name = "Статья"
    name_plural = "Статьи"
    icon = "fa-solid fa-newspaper"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        Article.status,
        Article.title,
        Article.author_user_id,
        Article.related_route_id,
        Article.is_featured,
        Article.like_count,
        Article.view_count,
        Article.created_at,
        Article.published_at,
    ]
    column_labels = {
        Article.status: "Статус",
        Article.title: "Заголовок",
        Article.author_user_id: "Автор",
        Article.related_route_id: "Маршрут",
        Article.related_place_id: "Локация",
        Article.moderator_note: "Заметка модератора",
        Article.moderated_at: "Модерирована",
        Article.created_at: "Создана",
        Article.published_at: "Опубликована",
        Article.updated_at: "Обновлена",
        Article.is_featured: "Избранное редакции",
        Article.like_count: "Лайков",
        Article.view_count: "Просмотров",
        Article.tags: "Теги",
    }
    column_formatters = {
        Article.status: format_article_status,
        Article.author_user_id: format_user_fk,
        Article.related_route_id: format_route_fk,
    }
    column_formatters_detail = {
        Article.status: format_article_status,
        Article.author_user_id: format_user_fk,
        Article.related_route_id: format_route_fk,
    }
    column_searchable_list = [Article.title]
    column_sortable_list = [
        Article.status,
        Article.created_at,
        Article.published_at,
    ]
    column_default_sort = (Article.created_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(Article.status),
        OperationColumnFilter(Article.author_user_id, title="ID автора"),
        OperationColumnFilter(Article.related_route_id, title="ID маршрута"),
    ]
    # Editable only for the moderator note; status moves through the
    # service so its notifications and published_at stamping cannot be
    # bypassed by editing the column directly.
    form_columns = [
        Article.moderator_note,
        Article.is_featured,
    ]
    form_args = {
        "moderator_note": {"label": "Заметка модератора"},
        "is_featured": {"label": "Избранное редакции"},
    }
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.author_user_id for row in pagination.rows],
        )
        request.state.route_names = await _preload_route_names(
            self.session_maker,
            [row.related_route_id for row in pagination.rows if row.related_route_id],
        )
        return pagination

    async def _set_status(self, request: Request, *, status_value: str) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        raw_pks = request.query_params.get("pks", "")
        article_ids: list[UUID] = []
        for raw in raw_pks.split(","):
            with contextlib.suppress(ValueError):
                article_ids.append(UUID(raw.strip()))
        if article_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                # Через сервис, а не присваиванием status: он ставит published_at,
                # moderated_at и шлёт автору уведомление о решении модератора.
                await article_service.set_article_status(
                    session,
                    article_ids=article_ids,
                    status=status_value,
                )
                for article_id in article_ids:
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=f"admin.article_{status_value}",
                        entity_type="article",
                        entity_id=str(article_id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
                if status_value == "published":
                    owners = (
                        await session.scalars(
                            select(Article.author_user_id).where(Article.id.in_(article_ids))
                        )
                    ).all()
                    for owner_id in set(owners):
                        await evaluate_achievements(session, owner_id, {"article"})
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="publish_articles",
        label="Опубликовать",
        confirmation_message=(
            "Опубликовать выбранные статьи? Будут пропущены те, что не находятся на модерации."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def publish_articles(self, request: Request) -> Response:
        return await self._set_status(request, status_value="published")

    @action(
        name="reject_articles",
        label="Отклонить",
        confirmation_message="Отклонить выбранные статьи?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_articles(self, request: Request) -> Response:
        return await self._set_status(request, status_value="rejected")


class ArticleBlockAdmin(ModelView, model=ArticleBlock):
    category = "Контент"
    category_icon = "fa-solid fa-newspaper"
    name = "Блок статьи"
    name_plural = "Блоки статей"
    icon = "fa-solid fa-layer-group"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        ArticleBlock.article_id,
        ArticleBlock.position,
        ArticleBlock.block_type,
        ArticleBlock.media_attachment_id,
        ArticleBlock.text_content,
    ]
    column_labels = {
        ArticleBlock.article_id: "Статья",
        ArticleBlock.position: "Позиция",
        ArticleBlock.block_type: "Тип",
        ArticleBlock.text_content: "Текст",
        ArticleBlock.media_attachment_id: "Изображение",
    }
    column_formatters = {ArticleBlock.media_attachment_id: format_article_block_image}
    column_formatters_detail = {ArticleBlock.media_attachment_id: format_article_block_image}
    column_sortable_list = [ArticleBlock.position]
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(ArticleBlock.block_type),
        OperationColumnFilter(ArticleBlock.article_id, title="ID статьи"),
    ]
    # Read-only: blocks are rebuilt as a set when the author edits the
    # article, so editing one here would be silently overwritten.
    can_create = False
    can_edit = False
    can_delete = False
    can_export = False
    page_size = 50

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.article_block_media = await _preload_article_block_media(
            self.session_maker,
            [row.media_attachment_id for row in pagination.rows],
        )
        return pagination

    async def get_object_for_details(self, request: Request) -> Any:
        model = await super().get_object_for_details(request)
        if model is not None:
            request.state.article_block_media = await _preload_article_block_media(
                self.session_maker,
                [model.media_attachment_id],
            )
        return model


class ArticleCommentAdmin(ModelView, model=ArticleComment):
    category = "Контент"
    category_icon = "fa-solid fa-newspaper"
    name = "Комментарий"
    name_plural = "Комментарии статей"
    icon = "fa-solid fa-comment-dots"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        ArticleComment.status,
        ArticleComment.article_id,
        ArticleComment.author_user_id,
        ArticleComment.body,
        ArticleComment.created_at,
    ]
    column_labels = {
        ArticleComment.status: "Статус",
        ArticleComment.article_id: "Статья",
        ArticleComment.author_user_id: "Автор",
        ArticleComment.body: "Текст",
        ArticleComment.reply_to_comment_id: "Ответ на",
        ArticleComment.moderator_note: "Заметка модератора",
        ArticleComment.moderated_at: "Модерирован",
        ArticleComment.created_at: "Создан",
        ArticleComment.updated_at: "Обновлён",
    }
    column_formatters = {
        ArticleComment.status: format_review_status,
        ArticleComment.author_user_id: format_user_fk,
    }
    column_formatters_detail = {
        ArticleComment.status: format_review_status,
        ArticleComment.author_user_id: format_user_fk,
    }
    column_searchable_list = [ArticleComment.body]
    column_sortable_list = [ArticleComment.status, ArticleComment.created_at]
    column_default_sort = (ArticleComment.created_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(ArticleComment.status),
        OperationColumnFilter(ArticleComment.article_id, title="ID статьи"),
        OperationColumnFilter(ArticleComment.author_user_id, title="ID автора"),
    ]
    form_columns = [
        ArticleComment.moderator_note,
    ]
    form_args = {
        "moderator_note": {"label": "Заметка модератора"},
    }
    can_create = False
    can_edit = True
    can_delete = False
    can_export = False
    page_size = 50

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.author_user_id for row in pagination.rows],
        )
        return pagination

    async def _set_status(self, request: Request, *, status_value: str) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        raw_pks = request.query_params.get("pks", "")
        comment_ids: list[UUID] = []
        for raw in raw_pks.split(","):
            with contextlib.suppress(ValueError):
                comment_ids.append(UUID(raw.strip()))
        if comment_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                # Через сервис, а не присваиванием status: он ставит
                # moderated_at и уведомляет автора статьи — но только когда
                # комментарий действительно стал видимым.
                await article_comment_service.set_comment_status(
                    session,
                    comment_ids=comment_ids,
                    status=status_value,
                )
                for comment_id in comment_ids:
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=f"admin.article_comment_{status_value}",
                        entity_type="article_comment",
                        entity_id=str(comment_id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="publish_article_comments",
        label="Одобрить",
        confirmation_message=(
            "Опубликовать выбранные комментарии? Будут пропущены те, что не находятся на модерации."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def publish_article_comments(self, request: Request) -> Response:
        return await self._set_status(request, status_value="published")

    @action(
        name="reject_article_comments",
        label="Отклонить",
        confirmation_message="Отклонить выбранные комментарии?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_article_comments(self, request: Request) -> Response:
        return await self._set_status(request, status_value="rejected")


class ContentReportAdmin(ModelView, model=ContentReport):
    """Очередь жалоб.

    Один список на все типы объектов: модератору нужен поток «что разбирать»,
    а не пять отдельных экранов. Жалоба ничего не скрывает сама — решение
    принимает человек, поэтому здесь есть статусы разбора и заметка.
    """

    category = "Жалобы"
    category_icon = "fa-solid fa-flag"
    permission_scope = "moderation"
    name = "Жалоба"
    name_plural = "Жалобы на контент"
    icon = "fa-solid fa-flag"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        ContentReport.status,
        ContentReport.target_type,
        ContentReport.reason,
        ContentReport.target_id,
        ContentReport.reporter_user_id,
        ContentReport.created_at,
    ]
    column_labels = {
        ContentReport.status: "Статус",
        ContentReport.target_type: "На что",
        ContentReport.target_id: "ID объекта",
        ContentReport.reason: "Причина",
        ContentReport.comment: "Комментарий",
        ContentReport.reporter_user_id: "Пожаловался",
        ContentReport.resolution_note: "Решение",
        ContentReport.resolved_by_user_id: "Разобрал",
        ContentReport.created_at: "Создана",
        ContentReport.updated_at: "Обновлена",
    }
    column_formatters = {
        ContentReport.status: format_report_status,
        ContentReport.reason: format_report_reason,
        ContentReport.target_type: format_report_target_type,
        ContentReport.reporter_user_id: format_user_fk,
    }
    column_formatters_detail = {
        ContentReport.status: format_report_status,
        ContentReport.reason: format_report_reason,
        ContentReport.target_type: format_report_target_type,
        ContentReport.reporter_user_id: format_user_fk,
    }
    column_searchable_list = [ContentReport.comment]
    column_sortable_list = [ContentReport.status, ContentReport.created_at]
    column_default_sort = (ContentReport.created_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(ContentReport.status),
        AllUniqueStringValuesFilter(ContentReport.target_type),
        AllUniqueStringValuesFilter(ContentReport.reason),
        OperationColumnFilter(ContentReport.target_id, title="ID объекта"),
    ]
    form_columns = [
        ContentReport.resolution_note,
    ]
    form_args = {
        "resolution_note": {"label": "Решение"},
    }
    can_create = False
    can_edit = True
    can_delete = False
    can_export = True
    page_size = 50

    @staticmethod
    def _allowed_types(request: Request, *, write: bool = False) -> tuple[str, ...]:
        suffix = "write" if write else "read"
        allowed: list[str] = []
        if require_permission(request, f"moderation_route.{suffix}"):
            allowed.extend(("route", "place"))
        if require_permission(request, f"moderation_content.{suffix}"):
            allowed.extend(("article", "article_comment"))
        return tuple(allowed)

    def list_query(self, request: Request) -> Any:
        return (
            super()
            .list_query(request)
            .where(ContentReport.target_type.in_(self._allowed_types(request)))
        )

    def count_query(self, request: Request) -> Any:
        return (
            super()
            .count_query(request)
            .where(ContentReport.target_type.in_(self._allowed_types(request)))
        )

    def details_query(self, request: Request) -> Any:
        return (
            super()
            .details_query(request)
            .where(ContentReport.target_type.in_(self._allowed_types(request)))
        )

    def form_edit_query(self, request: Request) -> Any:
        return (
            super()
            .form_edit_query(request)
            .where(ContentReport.target_type.in_(self._allowed_types(request, write=True)))
        )

    async def check_can_edit(self, request: Request, model: Any) -> bool:
        return bool(
            model is not None
            and model.target_type in self._allowed_types(request, write=True)
            and await super().check_can_edit(request, model)
        )

    async def list(self, request: Request) -> Any:
        pagination = await super().list(request)
        request.state.user_names = await _preload_user_names(
            self.session_maker,
            [row.reporter_user_id for row in pagination.rows],
        )
        return pagination

    async def _set_status(self, request: Request, *, status_value: str) -> Response:
        actor_id = session_principal_id(request)
        if actor_id is None:
            return RedirectResponse(str(request.url_for("admin:login")), status_code=302)
        raw_pks = request.query_params.get("pks", "")
        report_ids: list[UUID] = []
        for raw in raw_pks.split(","):
            with contextlib.suppress(ValueError):
                report_ids.append(UUID(raw.strip()))
        if report_ids:
            async with self.session_maker(expire_on_commit=False) as session:
                allowed_ids = await session.execute(
                    select(ContentReport.id).where(
                        ContentReport.id.in_(report_ids),
                        ContentReport.target_type.in_(self._allowed_types(request, write=True)),
                    )
                )
                if set(allowed_ids.scalars().all()) != set(report_ids):
                    return Response(status_code=403)
                await moderation_service.set_report_status(
                    session,
                    report_ids=report_ids,
                    status=status_value,
                    resolved_by_user_id=actor_id,
                )
                for report_id in report_ids:
                    await record_audit(
                        session,
                        actor_id=actor_id,
                        action=f"admin.content_report_{status_value}",
                        entity_type="content_report",
                        entity_id=str(report_id),
                        ip=request.client.host if request.client else None,
                    )
                await session.commit()
        return RedirectResponse(
            str(request.url_for("admin:list", identity=self.identity)),
            status_code=303,
        )

    @action(
        name="content_report_in_review",
        label="Взять в работу",
        confirmation_message="Пометить выбранные жалобы как «в работе»?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def take_reports(self, request: Request) -> Response:
        return await self._set_status(request, status_value="in_review")

    @action(
        name="content_report_resolved",
        label="Решена",
        confirmation_message="Пометить выбранные жалобы решёнными?",
        add_in_detail=True,
        add_in_list=True,
    )
    async def resolve_reports(self, request: Request) -> Response:
        return await self._set_status(request, status_value="resolved")

    @action(
        name="content_report_rejected",
        label="Отклонить",
        confirmation_message="Отклонить выбранные жалобы? Материал останется как есть.",
        add_in_detail=True,
        add_in_list=True,
    )
    async def reject_reports(self, request: Request) -> Response:
        return await self._set_status(request, status_value="rejected")


class CompanionInviteReportAdmin(ContentReportAdmin):
    """Жалобы на приглашения в группу попутчиков (спека 11b, D10).

    Отдельная очередь: жалуются не на материал, а на человека, который зовёт
    в совместный маршрут. «ID объекта» здесь это группа; организатор и
    маршрут видны в разделе групп.
    """

    identity = "companion-invite-report"
    name = "Жалоба на приглашение"
    name_plural = "Жалобы на приглашения"
    icon = "fa-solid fa-user-group"

    @staticmethod
    def _allowed_types(request: Request, *, write: bool = False) -> tuple[str, ...]:
        suffix = "write" if write else "read"
        if require_permission(request, f"moderation_content.{suffix}"):
            return ("companion_group",)
        return ()


class SupportHelpRevisionAdmin(ModelView, model=SupportHelpRevision):
    """Help articles, their publication state and how long it is good for.

    Publishing used to be a CLI run against the server against a manifest
    file. It is an editorial decision, so it belongs here, where the person
    making it is the one recorded as having made it.
    """

    category = "Поддержка"
    category_icon = "fa-solid fa-headset"
    name = "Статья справки"
    name_plural = "Справка"
    icon = "fa-solid fa-circle-question"
    column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
    column_list = [
        SupportHelpRevision.article_id,
        SupportHelpRevision.revision,
        SupportHelpRevision.app_version,
        SupportHelpRevision.title,
        SupportHelpRevision.status,
        SupportHelpRevision.review_until,
        SupportHelpRevision.published_at,
        SupportHelpRevision.approved_by,
        SupportHelpRevision.updated_at,
    ]
    column_labels = {
        SupportHelpRevision.id: "ID",
        SupportHelpRevision.article_id: "Статья",
        SupportHelpRevision.revision: "Ревизия",
        SupportHelpRevision.app_version: "Версия приложения",
        SupportHelpRevision.language: "Язык",
        SupportHelpRevision.category: "Раздел",
        SupportHelpRevision.faq_id: "ID в FAQ",
        SupportHelpRevision.title: "Заголовок",
        SupportHelpRevision.question: "Вопрос",
        SupportHelpRevision.body: "Текст",
        SupportHelpRevision.status: "Статус",
        SupportHelpRevision.approved_by: "Одобрил",
        SupportHelpRevision.published_at: "Опубликована",
        SupportHelpRevision.review_until: "Проверена до",
        SupportHelpRevision.content_hash: "Хеш текста",
        SupportHelpRevision.created_at: "Создана",
        SupportHelpRevision.updated_at: "Обновлена",
    }
    column_formatters = {
        SupportHelpRevision.status: format_help_status,
        SupportHelpRevision.review_until: format_help_review_until,
    }
    column_formatters_detail = {
        SupportHelpRevision.status: format_help_status,
        SupportHelpRevision.review_until: format_help_review_until,
    }
    column_searchable_list = [
        SupportHelpRevision.article_id,
        SupportHelpRevision.title,
        SupportHelpRevision.question,
    ]
    column_sortable_list = [
        SupportHelpRevision.article_id,
        SupportHelpRevision.app_version,
        SupportHelpRevision.status,
        SupportHelpRevision.review_until,
        SupportHelpRevision.published_at,
        SupportHelpRevision.updated_at,
    ]
    column_default_sort = (SupportHelpRevision.updated_at, True)
    column_filters: ClassVar[list[Any]] = [
        AllUniqueStringValuesFilter(SupportHelpRevision.status),
        AllUniqueStringValuesFilter(SupportHelpRevision.app_version),
        AllUniqueStringValuesFilter(SupportHelpRevision.category),
    ]
    # Text and identity are content-addressed: search matches embeddings on
    # `content_hash`, and the importer refuses a changed body under the same
    # revision. Editing them here would desync both.
    can_create = False
    can_delete = False
    can_edit = False
    page_size = 50

    def is_accessible(self, request: Request) -> bool:
        return require_permission(request, "support.read")

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @action(
        name="publish_help",
        label="Опубликовать",
        confirmation_message=(
            "Опубликовать выбранные статьи? Предыдущая опубликованная ревизия той же "
            "статьи будет отозвана, срок проверки — 90 дней."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def publish_help(self, request: Request) -> Response:
        return await self._publication_action(request, kind="publish")

    @action(
        name="withdraw_help",
        label="Отозвать",
        confirmation_message=(
            "Отозвать выбранные статьи? Они пропадут из поиска и из открытых ссылок; "
            "вернуть можно только новой ревизией."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def withdraw_help(self, request: Request) -> Response:
        return await self._publication_action(request, kind="withdraw")

    @action(
        name="extend_help_review",
        label="Продлить на 90 дней",
        confirmation_message=(
            "Продлить срок проверки выбранных опубликованных статей на 90 дней? "
            "Подтверждайте только то, что действительно перечитали."
        ),
        add_in_detail=True,
        add_in_list=True,
    )
    async def extend_help_review(self, request: Request) -> Response:
        return await self._publication_action(request, kind="extend")

    async def _publication_action(self, request: Request, *, kind: str) -> Response:
        referer = request.headers.get("referer") or str(
            request.url_for("admin:list", identity=self.identity)
        )
        actor_id = session_principal_id(request)
        if actor_id is None or not require_permission(request, "support.write"):
            Flash.error(request, "Недостаточно прав.")
            return RedirectResponse(referer, status_code=302)
        ids: list[UUID] = []
        for raw in request.query_params.get("pks", "").split(","):
            with contextlib.suppress(ValueError):
                ids.append(UUID(raw.strip()))
        if not ids:
            return RedirectResponse(referer, status_code=302)

        now = datetime.now(UTC)
        deadline = now + timedelta(days=DEFAULT_REVIEW_DAYS)
        async with self.session_maker(expire_on_commit=False) as session:
            principal = await session.get(AdminPrincipal, actor_id)
            approver = principal.login if principal is not None else str(actor_id)
            try:
                if kind == "publish":
                    outcome = await publish_revisions(
                        session,
                        revision_ids=ids,
                        approved_by=approver,
                        review_until=deadline,
                        now=now,
                    )
                    message = (
                        f"Опубликовано: {outcome.published}. "
                        f"Отозвано предыдущих: {outcome.withdrawn}. "
                        f"Проверена до {deadline:%d.%m.%Y}."
                    )
                    skipped = outcome.skipped
                elif kind == "withdraw":
                    changed = await withdraw_revisions(session, revision_ids=ids, now=now)
                    message = f"Отозвано статей: {changed}."
                    skipped = []
                else:
                    changed = await extend_review(
                        session, revision_ids=ids, review_until=deadline, now=now
                    )
                    message = f"Продлено статей: {changed}. Новый срок — {deadline:%d.%m.%Y}."
                    skipped = []
            except ValueError as exc:
                await session.rollback()
                Flash.error(request, str(exc))
                return RedirectResponse(referer, status_code=302)
            await record_audit(
                session,
                actor_id=actor_id,
                action=f"admin.support_help_{kind}",
                entity_type="support_help_revision",
                entity_id=",".join(str(i) for i in ids)[:200],
                ip=request.client.host if request.client else None,
            )
            await session.commit()
        if skipped:
            Flash.error(request, "Пропущено — " + "; ".join(skipped[:5]))
        Flash.success(
            request,
            message + " Не забудьте переиндексировать: поиск по смыслу читает отдельный индекс.",
        )
        return RedirectResponse(referer, status_code=302)


class SupportHelpIndexAdmin(BaseView):
    """Runs and reports the semantic index for the help corpus.

    The index is separate from the articles on purpose: it is tied to the
    model, the splitting rules and the text's hash, so publishing an article
    does not make it semantically searchable until this has run. That gap is
    invisible from the article list, which is what this page is for.
    """

    name = "Индекс справки"
    category = "Поддержка"
    category_icon = "fa-solid fa-headset"
    icon = "fa-solid fa-magnifying-glass-chart"

    session_maker: ClassVar[Any]

    def is_accessible(self, request: Request) -> bool:
        return require_permission(request, "support.read")

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/support/help-index", methods=["GET"], identity="support-help-index")
    async def show(self, request: Request) -> Response:
        if not require_permission(request, "support.read"):
            Flash.error(request, "Доступно только роли admin.")
            return RedirectResponse(request.url_for("admin:index"), status_code=303)
        settings: Settings = request.app.state.settings
        async with self.session_maker(expire_on_commit=False) as session:
            versions = list(
                (
                    await session.scalars(
                        select(SupportHelpRevision.app_version)
                        .distinct()
                        .order_by(SupportHelpRevision.app_version.desc())
                    )
                ).all()
            )
            selected = request.query_params.get("app_version") or (versions[0] if versions else "")
            coverage = await index_coverage(session, app_version=selected) if selected else None
        return await self.templates.TemplateResponse(
            request,
            "sqladmin/support_help_index.html",
            context={
                "versions": versions,
                "selected": selected,
                "coverage": coverage,
                "run": help_index_job.last_run,
                "busy": help_index_job.busy,
                "model_id": settings.rag_embedding_model,
                "semantic_enabled": settings.support_help_semantic_enabled,
                "model_supported": settings.rag_embedding_model in MINILM_ALIASES,
            },
        )

    @expose("/support/help-index/run", methods=["POST"])
    async def run(self, request: Request) -> Response:
        redirect_url = request.url_for("admin:view-support-help-index")
        if not require_permission(request, "support.write"):
            Flash.error(request, "Доступно только роли admin.")
            return RedirectResponse(redirect_url, status_code=303)
        form = await request.form()
        app_version = str(form.get("app_version") or "").strip()
        if not app_version:
            Flash.error(request, "Выберите версию приложения.")
            return RedirectResponse(redirect_url, status_code=303)
        settings: Settings = request.app.state.settings
        actor_id = session_principal_id(request)
        async with self.session_maker(expire_on_commit=False) as session:
            principal = await session.get(AdminPrincipal, actor_id) if actor_id else None
            actor = principal.login if principal is not None else None
            await record_audit(
                session,
                actor_id=actor_id,
                action="admin.support_help_reindex",
                entity_type="support_help_index",
                entity_id=app_version,
                ip=request.client.host if request.client else None,
                commit=True,
            )
        started = help_index_job.start(
            session_maker=self.session_maker,
            app_version=app_version,
            model_id=settings.rag_embedding_model,
            actor=actor,
        )
        if started:
            Flash.success(
                request,
                f"Индексация {app_version} запущена. Обновите страницу через несколько "
                "секунд — она идёт в фоне.",
            )
        elif help_index_job.busy:
            Flash.error(request, "Индексация уже идёт. Дождитесь её завершения.")
        else:
            Flash.error(request, help_index_job.last_run.error or "Не удалось запустить.")
        return RedirectResponse(
            request.url_for("admin:view-support-help-index").include_query_params(
                app_version=app_version
            ),
            status_code=303,
        )


def register_views(admin: Any, settings: Settings) -> None:
    show_debug = settings.otp_store_debug_code_enabled

    class OtpChallengeAdmin(ModelView, model=AuthOtpChallenge):
        category = "Пользователи"
        category_icon = "fa-solid fa-user-group"
        name = "OTP"
        name_plural = "OTP"
        icon = "fa-solid fa-sms"
        column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
        column_list = _otp_columns(show_debug_code=show_debug)
        column_labels = {
            AuthOtpChallenge.id: "ID",
            AuthOtpChallenge.phone_e164: "Телефон",
            AuthOtpChallenge.display_name: "Имя",
            AuthOtpChallenge.debug_code: "Код",
            AuthOtpChallenge.expires_at: "Истекает",
            AuthOtpChallenge.attempts: "Попытки",
            AuthOtpChallenge.consumed_at: "Использован",
            AuthOtpChallenge.created_at: "Создан",
        }
        column_formatters = {
            AuthOtpChallenge.debug_code: format_debug_code,
        }
        column_details_exclude_list = [AuthOtpChallenge.code_digest]
        column_searchable_list = [
            AuthOtpChallenge.phone_e164,
            AuthOtpChallenge.display_name,
        ]
        column_sortable_list = [
            AuthOtpChallenge.created_at,
            AuthOtpChallenge.expires_at,
            AuthOtpChallenge.phone_e164,
        ]
        column_default_sort = (AuthOtpChallenge.created_at, True)
        column_filters = [
            OperationColumnFilter(AuthOtpChallenge.phone_e164, title="Телефон"),
            OtpLinkedUserIdFilter(),
        ]
        can_create = False
        can_edit = False
        can_delete = False
        page_size = 50

    class PhoneChangeChallengeAdmin(ModelView, model=AuthPhoneChangeChallenge):
        category = "Пользователи"
        category_icon = "fa-solid fa-user-group"
        name = "Смена телефона"
        name_plural = "Смена телефона"
        icon = "fa-solid fa-mobile"
        column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
        column_list = _phone_change_columns(show_debug_code=show_debug)
        column_labels = {
            AuthPhoneChangeChallenge.id: "ID",
            AuthPhoneChangeChallenge.user_id: "Пользователь",
            AuthPhoneChangeChallenge.phone_e164: "Новый телефон",
            AuthPhoneChangeChallenge.debug_code: "Код",
            AuthPhoneChangeChallenge.expires_at: "Истекает",
            AuthPhoneChangeChallenge.attempts: "Попытки",
            AuthPhoneChangeChallenge.consumed_at: "Использован",
            AuthPhoneChangeChallenge.created_at: "Создан",
        }
        column_formatters = {
            AuthPhoneChangeChallenge.debug_code: format_debug_code,
            AuthPhoneChangeChallenge.user_id: format_user_id_peek,
        }
        column_details_exclude_list = [AuthPhoneChangeChallenge.code_digest]
        column_searchable_list = [AuthPhoneChangeChallenge.phone_e164]
        column_sortable_list = [
            AuthPhoneChangeChallenge.created_at,
            AuthPhoneChangeChallenge.phone_e164,
        ]
        column_default_sort = (AuthPhoneChangeChallenge.created_at, True)
        column_filters = [
            OperationColumnFilter(AuthPhoneChangeChallenge.phone_e164, title="Телефон"),
            OperationColumnFilter(AuthPhoneChangeChallenge.user_id, title="ID пользователя"),
        ]
        can_create = False
        can_edit = False
        can_delete = False
        page_size = 50

    class SmsDeliveryJobAdmin(ModelView, model=SmsDeliveryJob):
        category = "Пользователи"
        category_icon = "fa-solid fa-user-group"
        name = "SMS-доставка"
        name_plural = "SMS-доставка"
        icon = "fa-solid fa-comment-sms"
        column_type_formatters = ADMIN_COLUMN_TYPE_FORMATTERS
        column_list = [
            SmsDeliveryJob.phone_e164,
            SmsDeliveryJob.status,
            SmsDeliveryJob.attempts,
            SmsDeliveryJob.provider_sms_id,
            SmsDeliveryJob.last_error,
            SmsDeliveryJob.created_at,
            SmsDeliveryJob.updated_at,
        ]
        column_labels = {
            SmsDeliveryJob.phone_e164: "Телефон",
            SmsDeliveryJob.otp_challenge_id: "OTP",
            SmsDeliveryJob.phone_change_challenge_id: "Смена телефона",
            SmsDeliveryJob.status: "Статус",
            SmsDeliveryJob.attempts: "Попытки",
            SmsDeliveryJob.next_attempt_at: "Следующая попытка",
            SmsDeliveryJob.provider_sms_id: "ID SMS Aero",
            SmsDeliveryJob.last_error: "Последняя ошибка",
            SmsDeliveryJob.created_at: "Создано",
            SmsDeliveryJob.updated_at: "Обновлено",
        }
        column_formatters = {SmsDeliveryJob.status: format_sms_delivery_status}
        column_formatters_detail = column_formatters
        column_details_exclude_list = [SmsDeliveryJob.plaintext_code, SmsDeliveryJob.encrypted_code]
        column_searchable_list = [SmsDeliveryJob.phone_e164, SmsDeliveryJob.provider_sms_id]
        column_sortable_list = [
            SmsDeliveryJob.created_at,
            SmsDeliveryJob.updated_at,
            SmsDeliveryJob.status,
        ]
        column_default_sort = (SmsDeliveryJob.created_at, True)
        column_filters = [
            AllUniqueStringValuesFilter(SmsDeliveryJob.status, title="Статус"),
            OperationColumnFilter(SmsDeliveryJob.phone_e164, title="Телефон"),
        ]
        can_create = False
        can_edit = False
        can_delete = False
        page_size = 50

    admin.add_view(UserAdmin)
    admin.add_view(UserExpertStatusEventAdmin)
    admin.add_view(TravelPlusSubscriptionAdmin)
    admin.add_view(TravelRankAdmin)
    admin.add_view(OtpChallengeAdmin)
    admin.add_view(PhoneChangeChallengeAdmin)
    admin.add_view(SmsDeliveryJobAdmin)
    admin.add_view(SupportTicketAdmin)
    admin.add_view(SupportMessageAdmin)
    admin.add_view(PlaceAdmin)
    admin.add_view(PlacePricesAdmin)
    admin.add_view(AppErrorsAdmin)
    admin.add_view(RouteAdmin)
    admin.add_view(RouteReviewAdmin)
    admin.add_view(ArticleAdmin)
    admin.add_view(ArticleBlockAdmin)
    admin.add_view(ArticleCommentAdmin)
    admin.add_view(ContentReportAdmin)
    admin.add_view(CompanionInviteReportAdmin)
    admin.add_view(PlaceReviewAdmin)
    admin.add_view(AdminPrincipalAdmin)
    admin.add_view(AdminRoleBindingAdmin)
    admin.add_view(AccessPermissionsAdmin)
    admin.add_view(AdminAuditEventAdmin)
    admin.add_view(AchievementsOperationsAdmin)
    admin.add_view(RouteStructureAdmin)
    admin.add_view(DifficultyFeedbackAdmin)
    admin.add_view(SkipSignalsAdmin)
    admin.add_view(RouteRevisionAdmin)
    admin.add_view(TransitAdmin)
    admin.add_view(TransitLineAdmin)
    admin.add_view(AchievementAdmin)
    admin.add_view(AchievementActionAdmin)
    admin.add_view(UserAchievementAdmin)
    admin.add_view(RouteExecutionAdmin)
    admin.add_view(RouteExecutionStopAdmin)
    admin.add_view(RecommendationDeckItemAdmin)
    admin.add_view(RecommendationFeedbackAdmin)
    admin.add_view(CountryAdmin)
    admin.add_view(RegionAdmin)
    admin.add_view(LocalityAdmin)
    admin.add_view(CategoryAdmin)
    admin.add_view(RoadEventAdmin)
    admin.add_view(NotificationAdmin)
    admin.add_view(DeviceTokenAdmin)
    admin.add_view(PlaceImageAdmin)
    admin.add_view(MediaAttachmentAdmin)
    admin.add_view(CompanyDetailsAdmin)
    admin.add_view(SupportHelpRevisionAdmin)
    admin.add_view(SupportHelpIndexAdmin)
    admin.add_view(RuntimeConfigAdmin)
    admin.add_view(SmsConfigAdmin)
    admin.add_view(AppUpdateConfigAdmin)
    admin.add_view(MountainConfigAdmin)
    admin.add_view(CostConfigAdmin)
    admin.add_view(RoutePointsHoldAdmin)
    admin.add_view(UserFraudStateAdmin)
    admin.add_view(RoutePaceViolationAdmin)
    admin.add_view(AntiFraudConfigAdmin)
    admin.add_view(StatsAdmin)
    # add_base_view (unlike add_model_view) does not wire session_maker —
    # BaseView has no bound model for SQLAdmin to infer a session from. A
    # real sqladmin.Admin always has one; lightweight `register_views(fake,
    # settings)` test doubles used to introspect ModelView attributes may
    # not, so this stays optional rather than a hard requirement.
    session_maker = getattr(admin, "session_maker", None)
    if session_maker is not None:
        RuntimeConfigAdmin.session_maker = session_maker
        SmsConfigAdmin.session_maker = session_maker
        AppUpdateConfigAdmin.session_maker = session_maker
        MountainConfigAdmin.session_maker = session_maker
        CostConfigAdmin.session_maker = session_maker
        AntiFraudConfigAdmin.session_maker = session_maker
        AchievementsOperationsAdmin.session_maker = session_maker
        RouteStructureAdmin.session_maker = session_maker
        DifficultyFeedbackAdmin.session_maker = session_maker
        SkipSignalsAdmin.session_maker = session_maker
        PlacePricesAdmin.session_maker = session_maker
        AppErrorsAdmin.session_maker = session_maker
        RouteRevisionAdmin.session_maker = session_maker
        TransitAdmin.session_maker = session_maker
        TransitLineAdmin.session_maker = session_maker
        StatsAdmin.session_maker = session_maker
        SupportHelpIndexAdmin.session_maker = session_maker
        AccessPermissionsAdmin.session_maker = session_maker
