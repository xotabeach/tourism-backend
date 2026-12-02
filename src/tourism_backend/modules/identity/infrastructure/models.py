from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from tourism_backend.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

PREFERENCE_CATEGORIES = (
    "Природа",
    "Гастрономия",
    "История",
    "Смотровые",
    "Романтика",
    "Семейное",
)

# Earlier vocabularies (the first profile quiz, the AI chat's interest chips)
# folded into the current one. Lower-case keys; anything absent is dropped.
LEGACY_PREFERENCE_CATEGORIES: dict[str, str] = {
    "природа": "Природа",
    "море": "Природа",
    "пляж": "Природа",
    "лес": "Природа",
    "леса": "Природа",
    "водопады": "Природа",
    "горы": "Смотровые",
    "смотровые": "Смотровые",
    "смотровые площадки": "Смотровые",
    "фото": "Смотровые",
    "еда": "Гастрономия",
    "вино": "Гастрономия",
    "гастрономия": "Гастрономия",
    "история": "История",
    "романтика": "Романтика",
    "семейное": "Семейное",
    "с детьми": "Семейное",
}

PREFERENCE_DURATIONS = ("d1_2", "d3_5", "d6_7", "d7plus")
PREFERENCE_TRANSPORTS = ("car",)


def to_preference_categories(values: list[str] | tuple[str, ...]) -> list[str]:
    """Map any interest words onto the profile vocabulary, keeping order."""
    out: list[str] = []
    for value in values:
        mapped = LEGACY_PREFERENCE_CATEGORIES.get(str(value).casefold().strip())
        if mapped and mapped not in out:
            out.append(mapped)
    return out


PREFERENCE_DIFFICULTIES = ("easy", "moderate", "hard")


class User(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("phone_e164", name="uq_users_phone_e164"),
        CheckConstraint(
            "invite_policy IN ('mutual', 'nobody')",
            name="invite_policy",
        ),
        CheckConstraint(
            "travel_plus_plan IS NULL OR travel_plus_plan IN ('monthly', 'yearly')",
            name="travel_plus_plan",
        ),
        CheckConstraint(
            "bean_kind IS NULL OR bean_kind IN ('pin', 'tall', 'small', 'round')",
            name="bean_kind",
        ),
        CheckConstraint(
            "preferred_difficulty IS NULL OR preferred_difficulty IN ('easy', 'moderate', 'hard')",
            name="preferred_difficulty",
        ),
        CheckConstraint(
            "preferred_duration IS NULL OR "
            "preferred_duration IN ('d1_2', 'd3_5', 'd6_7', 'd7plus')",
            name="preferred_duration",
        ),
        CheckConstraint(
            "preferred_transport IS NULL OR preferred_transport IN ('car')",
            name="preferred_transport",
        ),
    )

    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    privacy_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    personal_data_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    notify_push_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    notify_sms_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    notify_haptics_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    is_expert: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    # A service profile (the КРЫМТРИП editorial one): owns editorial routes and
    # articles, can be followed, never signs in, never earns points or a place
    # in the ratings, cannot be blocked or deleted (spec 16, D6, D18).
    is_system_account: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    # A team member's own account. Its views, favourites and runs never
    # count towards popularity (spec 19, D45); set from the admin panel.
    is_internal_account: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    travel_plus_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    travel_plus_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    travel_plus_plan: Mapped[str | None] = mapped_column(String(16), nullable=True)
    travel_points: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    rank_id: Mapped[UUID] = mapped_column(
        ForeignKey("travel_ranks.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        default=UUID("00000000-0000-0000-0000-000000000101"),
        server_default="00000000-0000-0000-0000-000000000101",
    )
    preferred_categories: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    preferred_difficulty: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # «Длительность маршрута» and «На транспорте» of the profile quiz; same
    # values the route-match form uses, so they can seed it.
    preferred_duration: Mapped[str | None] = mapped_column(String(8), nullable=True)
    preferred_transport: Mapped[str | None] = mapped_column(String(8), nullable=True)
    travels_with_kids: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    travels_with_pets: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    preferences_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    #: The hat on this person's companion character (BACKEND-65); None is
    #: the hat the account was given.
    bean_hat: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Which of the four characters and what it wears (BACKEND-71); None
    #: is the build the account was given and no clothes.
    bean_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    bean_outfit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Who may invite this person to a group or to co-author a route
    #: (spec 11b D15): mutual followers, or nobody.
    invite_policy: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="mutual",
        server_default="mutual",
    )


#: The "Эксперт" rank — admin-granted only (see admin.user_grant_expert /
#: admin.user_revoke_expert), never reachable through travel_points. Its
#: min_points is set far above anything reachable, and rank-sync code paths
#: additionally skip recomputing rank_id from points while is_expert is set,
#: so an admin-granted expert can never be silently demoted or promoted into
#: this rank by the points system.
EXPERT_RANK_ID = UUID("00000000-0000-0000-0000-000000000106")


class TravelRank(Base):
    __tablename__ = "travel_ranks"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    min_points: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    next_rank_points: Mapped[int] = mapped_column(Integer, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)


class Achievement(Base):
    __tablename__ = "achievements"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(String(240), nullable=False)
    # What the traveller must do. Seeded from `description`, which already
    # held the rule text, so editors can now split flavour from the rule.
    how_to_earn: Mapped[str] = mapped_column(String(240), nullable=False, server_default="")
    # Icon key resolved by the app; free-form so new badges need no release.
    icon_slug: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)


class UserAchievement(Base):
    __tablename__ = "user_achievements"
    __table_args__ = (
        CheckConstraint("source IN ('rule', 'backfill', 'operator')", name="source"),
        CheckConstraint(
            "source <> 'operator' OR (reason IS NOT NULL AND length(trim(reason)) > 0)",
            name="operator_reason",
        ),
    )

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    achievement_id: Mapped[UUID] = mapped_column(
        ForeignKey("achievements.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    unlocked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, server_default="rule")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    granted_by_admin_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("admin_principals.id", ondelete="SET NULL"), nullable=True
    )
    celebrated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AchievementAdminAction(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "achievement_admin_actions"
    __table_args__ = (
        CheckConstraint("action IN ('grant', 'revoke')", name="action"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_required"),
    )

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    achievement_id: Mapped[UUID] = mapped_column(ForeignKey("achievements.id", ondelete="CASCADE"))
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    admin_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("admin_principals.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProfileLike(Base):
    __tablename__ = "profile_likes"
    __table_args__ = (CheckConstraint("liker_id <> liked_user_id", name="not_self"),)

    liker_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    liked_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    awarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserBeanHat(Base):
    """A hat a person owns beyond what is free or earned (bought, granted)."""

    __tablename__ = "user_bean_hats"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    hat_slug: Mapped[str] = mapped_column(String(32), primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserBlock(Base):
    """One person blocked another (spec 11b D15).

    Works both ways: neither can invite the other, and they never share a
    group of companions or a route as co-authors.
    """

    __tablename__ = "user_blocks"
    __table_args__ = (CheckConstraint("blocker_id <> blocked_user_id", name="not_self"),)

    blocker_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    blocked_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserExpertStatusEvent(Base, UUIDPrimaryKeyMixin):
    """Append-only audit trail for expert status changes.

    ``users.is_expert`` remains the fast, canonical current value. This table
    answers who changed it and when without introducing a second source of
    truth for profile reads.
    """

    __tablename__ = "user_expert_status_events"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    is_expert: Mapped[bool] = mapped_column(Boolean, nullable=False)
    changed_by_principal_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("admin_principals.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuthPhoneChangeChallenge(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "auth_phone_change_challenges"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    code_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # Local/test troubleshooting copy controlled by AUTH_OTP_STORE_DEBUG_CODE.
    # Never set in staging/production, including when real SMS delivery is enabled.
    debug_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuthOtpChallenge(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "auth_otp_challenges"

    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    code_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # See AuthPhoneChangeChallenge.debug_code.
    debug_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SmsDeliveryJob(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Durable delivery attempt for an OTP generated by either auth flow."""

    __tablename__ = "sms_delivery_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed')",
            name="status",
        ),
        CheckConstraint(
            "(otp_challenge_id IS NOT NULL AND phone_change_challenge_id IS NULL) OR "
            "(otp_challenge_id IS NULL AND phone_change_challenge_id IS NOT NULL)",
            name="exactly_one_challenge",
        ),
    )

    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    plaintext_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    encrypted_code: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    otp_challenge_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("auth_otp_challenges.id", ondelete="CASCADE"),
        nullable=True,
        unique=True,
    )
    phone_change_challenge_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("auth_phone_change_challenges.id", ondelete="CASCADE"),
        nullable=True,
        unique=True,
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    provider_sms_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class AuthRefreshSession(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "auth_refresh_sessions"
    __table_args__ = (
        UniqueConstraint("token_digest", name="uq_auth_refresh_sessions_token_digest"),
    )

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    family_id: Mapped[UUID] = mapped_column(nullable=False, index=True)
    device_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by_id: Mapped[UUID | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
