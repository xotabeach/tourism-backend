from datetime import datetime
from typing import Any
from uuid import UUID

from geoalchemy2 import Geography
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from tourism_backend.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from tourism_backend.db.mixins import EditorialSourceMixin


class Route(Base, UUIDPrimaryKeyMixin, TimestampMixin, EditorialSourceMixin):
    __tablename__ = "routes"
    __table_args__ = (
        CheckConstraint("scenery_score BETWEEN 0 AND 5", name="scenery_score"),
        CheckConstraint("photo_quality_score BETWEEN 0 AND 5", name="photo_quality_score"),
        UniqueConstraint("region_id", "slug", name="uq_routes_region_slug"),
        Index(
            "ix_routes_public_catalog",
            "source",
            "visibility",
            "lifecycle_status",
            "region_id",
        ),
        CheckConstraint(
            "source IN ('editorial', 'generated', 'user_created')",
            name="source",
        ),
        CheckConstraint(
            "visibility IN ('private', 'unlisted', 'public')",
            name="visibility",
        ),
        CheckConstraint(
            "lifecycle_status IN ('draft', 'active', 'archived')",
            name="lifecycle_status",
        ),
        CheckConstraint(
            "publication_status IN ('draft', 'pending_review', 'published', 'rejected', 'deleted')",
            name="publication_status",
        ),
        CheckConstraint("base_mode IN ('walk', 'car', 'mixed')", name="base_mode"),
        CheckConstraint("price_level IS NULL OR price_level BETWEEN 1 AND 4", name="price_level"),
        # One device-generated key per author's draft: a retry after a lost
        # response finds the draft it already created instead of making another.
        Index(
            "uq_routes_owner_client_draft",
            "owner_user_id",
            "client_draft_id",
            unique=True,
            postgresql_where=text(
                "client_draft_id IS NOT NULL AND publication_status <> 'deleted'"
            ),
        ),
        Index(
            "uq_routes_one_revision",
            "revision_of_route_id",
            unique=True,
            postgresql_where=text(
                "revision_of_route_id IS NOT NULL AND publication_status <> 'deleted'"
            ),
        ),
        Index(
            "ix_routes_moderation_queue",
            "publication_status",
            "source",
            "updated_at",
        ),
    )

    scenery_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    photo_quality_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    showcase_cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    showcase_review_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    region_id: Mapped[UUID] = mapped_column(
        ForeignKey("regions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    owner_user_id: Mapped[UUID | None] = mapped_column(nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(150), nullable=False)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    visibility: Mapped[str] = mapped_column(String(32), nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False)
    publication_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="published",
        server_default="published",
        index=True,
    )
    estimated_duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    distance_meters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    difficulty: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Spec 17: the estimate from the route's own days, the estimate from the
    # days the norms give (points and achievements), the author's or the
    # editors' rating, and what people see. ``difficulty`` above is the word
    # older clients read, kept in step with ``difficulty_level``.
    difficulty_auto: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    difficulty_reward: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    difficulty_manual: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # author / editorial / legacy (a rating from before spec 17, shown as is)
    difficulty_manual_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    difficulty_level: Mapped[int | None] = mapped_column(SmallInteger, nullable=True, index=True)
    difficulty_confidence: Mapped[str | None] = mapped_column(String(8), nullable=True)
    difficulty_formula_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # «Горный маршрут» chosen by a moderator or an editor (BACKEND-39); None
    # leaves it to the numbers (routes/application/mountain.py).
    mountain_manual: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    budget_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    seasonality: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    transport_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_round_trip: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    suitable_for_children: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    pets_allowed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # The «Море» tag (BACKEND-19): a stop on a beach or by the shore. Worked
    # out from the stops (routes/application/seaside.py), an editor can fix
    # it in the admin.
    is_seaside: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    accessibility: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    geometry = mapped_column(Geography(geometry_type="LINESTRING", srid=4326), nullable=True)
    author_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    typical_crowding: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="unknown",
        server_default="unknown",
    )
    price_min_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_max_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: What the route costs a person, with its parts (spec 33); written by
    #: ``route_cost.refresh_route_cost`` only.
    cost: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: 1 «Экономно» … 4 «Без ограничений»; None while the cost is not known.
    price_level: Mapped[int | None] = mapped_column(SmallInteger, nullable=True, index=True)
    client_draft_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Days and segments (spec 14). ``transport_mode`` keeps whatever spelling
    # clients sent; ``base_mode`` is its normalised walk/car/mixed.
    base_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="walk", server_default="walk"
    )
    needs_public_transport: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # The author or an editor moved a day boundary: automatic splitting
    # leaves the days alone from then on (spec 14, D8).
    days_manual: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Place ids after which the author or an editor ended a day, in route
    # order; stops themselves are recreated on every save (spec 14a).
    day_breaks: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Car parks editors chose, {place_id: [lng, lat]} (spec 14b); kept by
    # place so they survive the stops being recreated.
    parking_overrides: Mapped[dict[str, list[float]] | None] = mapped_column(JSONB, nullable=True)
    # Why a moderator returned the route to its author (spec 15, D6): a code
    # from routes/application/rejection.py and the moderator's own words.
    # Cleared when the author sends the route for review again.
    rejection_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    moderator_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Spec 19: 0..100 from what people do in the app only, recalculated
    # nightly by scripts/recalculate_popularity.py.
    popularity: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    popularity_people: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_popular: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    popularity_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    has_hard_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # The cover picked by the editors from a stop's photos (spec 16a, D33).
    # Empty means the first stop that has a cover photo, as before.
    cover_place_image_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("place_images.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # An edit of a published route (spec 15, D5): a row of its own that
    # replaces the route's content once approved. Never listed anywhere.
    revision_of_route_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"), nullable=True
    )
    # When an approved edit last replaced this route's content (D6).
    content_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The owner pressed «Опубликовать» on the route as it is now; any edit
    # clears it (spec 11c D7).
    owner_consented_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RouteCoauthor(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A co-author of a user route (spec 11c, D7).

    Chosen by the owner on the publish page, up to three. The route goes to
    the moderator once the owner and every co-author pressed «Опубликовать»
    on the same version.
    """

    __tablename__ = "route_coauthors"
    __table_args__ = (
        CheckConstraint(
            "state IN ('invited', 'joined', 'declined', 'removed', 'left')", name="state"
        ),
        UniqueConstraint("route_id", "user_id", name="uq_route_coauthors_route_user"),
        Index("ix_route_coauthors_user_state", "user_id", "state"),
    )

    route_id: Mapped[UUID] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    invited_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RouteStop(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "route_stops"
    __table_args__ = (
        UniqueConstraint("route_id", "position", name="uq_route_stops_route_position"),
        CheckConstraint("position >= 1", name="position_positive"),
        CheckConstraint("time_of_day IN ('any', 'dark', 'dawn')", name="time_of_day"),
    )

    route_id: Mapped[UUID] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    place_id: Mapped[UUID] = mapped_column(
        ForeignKey("places.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    place_entrance_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("place_entrances.id", ondelete="SET NULL"),
        nullable=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    visit_duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_optional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # «в тёмное время» / «к рассвету» (spec 14, D11).
    time_of_day: Mapped[str] = mapped_column(
        String(8), nullable=False, default="any", server_default="any"
    )


class RouteDay(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A continuous run of a route's stops walked or driven in one day."""

    __tablename__ = "route_days"
    __table_args__ = (
        UniqueConstraint("route_id", "day_index", name="uq_route_days_route_day"),
        CheckConstraint("day_index >= 1", name="day_index_positive"),
        CheckConstraint("boundary_source IN ('auto', 'manual')", name="boundary_source"),
    )

    route_id: Mapped[UUID] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    day_index: Mapped[int] = mapped_column(Integer, nullable=False)
    first_stop_id: Mapped[UUID] = mapped_column(
        ForeignKey("route_stops.id", ondelete="CASCADE"), nullable=False
    )
    last_stop_id: Mapped[UUID] = mapped_column(
        ForeignKey("route_stops.id", ondelete="CASCADE"), nullable=False
    )
    boundary_source: Mapped[str] = mapped_column(
        String(8), nullable=False, default="auto", server_default="auto"
    )
    overnight_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    overloaded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    difficulty: Mapped[str | None] = mapped_column(String(32), nullable=True)
    difficulty_level: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)


class RouteSegment(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One stretch of a leg between two stops, travelled one way."""

    __tablename__ = "route_segments"
    __table_args__ = (
        UniqueConstraint("route_id", "leg_index", "seq", name="uq_route_segments_leg_seq"),
        CheckConstraint("leg_index >= 0 AND seq >= 0", name="order_non_negative"),
        CheckConstraint(
            "mode IN ('walk', 'car', 'bus', 'trolleybus', 'train', 'cable_car', 'ferry')",
            name="mode",
        ),
        CheckConstraint("role IN ('main', 'approach', 'return')", name="role"),
        CheckConstraint("origin IN ('router', 'synthetic', 'editor', 'transit')", name="origin"),
        CheckConstraint("price_amount IS NULL OR price_amount >= 0", name="price_amount"),
    )

    route_id: Mapped[UUID] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    leg_index: Mapped[int] = mapped_column(Integer, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_stop_id: Mapped[UUID] = mapped_column(
        ForeignKey("route_stops.id", ondelete="CASCADE"), nullable=False
    )
    to_stop_id: Mapped[UUID] = mapped_column(
        ForeignKey("route_stops.id", ondelete="CASCADE"), nullable=False
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="main")
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    distance_meters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    elevation_gain_meters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    elevation_loss_meters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    geometry = mapped_column(Geography(geometry_type="LINESTRING", srid=4326), nullable=True)
    quality_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # A 12b transit line once public transport is routed; free text until then.
    transit_line_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Ticket per person in roubles, set by an editor (spec 33, D14). Kept
    #: through rebuilds while the same two stops are joined the same way.
    price_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class RouteReview(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "route_reviews"
    __table_args__ = (
        CheckConstraint("rating >= 1 AND rating <= 5", name="rating_range"),
        CheckConstraint(
            "status IN ('pending_review', 'published', 'rejected', 'deleted')",
            name="status",
        ),
        Index("ix_route_reviews_route_status_created", "route_id", "status", "created_at"),
        Index("ix_route_reviews_moderation_queue", "status", "created_at"),
        Index(
            "ix_route_reviews_route_author_status",
            "route_id",
            "author_user_id",
            "status",
        ),
    )

    route_id: Mapped[UUID] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    author_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reply_to_review_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("route_reviews.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    body: Mapped[str] = mapped_column(String(2000), nullable=False)
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending_review")
    moderator_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    moderated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
