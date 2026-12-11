"""An author's own route: drafts, days, sending to moderation and taking back."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from typing import cast as type_cast
from uuid import UUID, uuid4

from geoalchemy2 import Geometry, WKTElement
from geoalchemy2.functions import ST_X, ST_Y
from redis.asyncio import Redis
from sqlalchemy import (
    cast,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tourism_backend.api.errors import AppError
from tourism_backend.config import get_settings
from tourism_backend.modules.geography.infrastructure.models import Region
from tourism_backend.modules.media.infrastructure.models import MediaAttachment
from tourism_backend.modules.places.infrastructure.models import Place
from tourism_backend.modules.route_builder.application.routing import (
    TransportMode,
)
from tourism_backend.modules.routes.application import coauthors
from tourism_backend.modules.routes.application.difficulty import (
    lowest_manual_level,
)
from tourism_backend.modules.routes.application.route_catalog import (
    author_rejection_text,
)
from tourism_backend.modules.routes.application.route_detail import (
    _days_for_route,
)
from tourism_backend.modules.routes.application.route_preview import (
    CAR_TAG,
    _route_geometry_for_places,
)
from tourism_backend.modules.routes.application.route_revisions import (
    apply_revision,
    ensure_revision,
    retire_revision,
    revision_of,
)
from tourism_backend.modules.routes.application.schemas import (
    RouteDayOut,
    RoutePublicationStatus,
    RouteRevisionStatus,
    UserRouteDraftIn,
    UserRouteDraftOut,
    UserRouteEditableOut,
    UserRouteEditablePlaceOut,
    UserRouteMediaOut,
)
from tourism_backend.modules.routes.application.seaside import is_seaside as stops_are_seaside
from tourism_backend.modules.routes.application.structure import refresh_route_structure
from tourism_backend.modules.routes.application.submit_checks import (
    SubmitFacts,
    SubmitReport,
    check_submission,
)
from tourism_backend.modules.routes.infrastructure.models import (
    Route,
    RouteDay,
    RouteStop,
)


async def set_user_route_days(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
    ends_after_stop_ids: Sequence[UUID],
) -> list[RouteDayOut]:
    """The author ends days after these stops («закончить день здесь», D7).

    The boundaries are kept by place, so they survive the author's next save
    of the stops; from now on the days are not recomputed (D8).
    """
    public, route = await _edit_target(session, route_id=route_id, owner_user_id=owner_user_id)
    stops = (
        await session.execute(
            select(RouteStop.id, RouteStop.place_id)
            .where(RouteStop.route_id == route.id)
            .order_by(RouteStop.position)
        )
    ).all()
    order = {stop_id: index for index, (stop_id, _place) in enumerate(stops)}
    if public is not route:
        # The author may still be looking at the published version: its stop
        # ids name the same places in the same order while the stops are
        # unchanged in the edit.
        published = (
            await session.execute(
                select(RouteStop.id, RouteStop.place_id)
                .where(RouteStop.route_id == public.id)
                .order_by(RouteStop.position)
            )
        ).all()
        for index, (stop_id, place_id) in enumerate(published):
            if index < len(stops) and stops[index][1] == place_id:
                order[stop_id] = index
    chosen = [order.get(stop_id) for stop_id in ends_after_stop_ids]
    if (
        any(index is None for index in chosen)
        or chosen != sorted(set(chosen))  # type: ignore[type-var]
        or (chosen and chosen[-1] == len(stops) - 1)
    ):
        raise AppError(
            code="invalid_day_breaks",
            message="Дни заканчиваются после точек маршрута по порядку, кроме последней",
            status_code=422,
        )
    route.day_breaks = [str(stops[index][1]) for index in chosen if index is not None]
    route.days_manual = True
    route.updated_at = datetime.now(UTC)
    await refresh_route_structure(session, route)
    await session.commit()
    return await _days_for_route(session, route.id)


async def reset_user_route_days(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> list[RouteDayOut]:
    """«Разделить заново»: back to the days the route's norms give (D8)."""
    _public, route = await _edit_target(session, route_id=route_id, owner_user_id=owner_user_id)
    route.day_breaks = None
    route.days_manual = False
    route.updated_at = datetime.now(UTC)
    await refresh_route_structure(session, route)
    await session.commit()
    return await _days_for_route(session, route.id)


# A published route is editable, but never in place: the edit is kept as a
# version beside it and replaces it only after review (spec 15, D5), so
# moderation cannot be bypassed by publishing something plain and swapping
# the stops afterwards. `pending_review` is editable in place; nothing has
# been approved yet.
_EDITABLE_ROUTE_STATUSES = frozenset({"draft", "rejected", "pending_review", "published"})


def _take_manual_difficulty(
    route: Route, payload: UserRouteDraftIn, *, shown_before: int | None
) -> None:
    """The author's rating from an editor save (spec 17, D9, D15)."""
    if payload.difficulty_manual is True:
        route.difficulty_manual = payload.difficulty
        route.difficulty_manual_by = "author"
    elif payload.difficulty_manual is False:
        if route.difficulty_manual_by != "editorial":
            route.difficulty_manual = None
            route.difficulty_manual_by = None
    elif route.difficulty_manual_by == "author" and payload.difficulty != shown_before:
        # An older app: it always sends a number, a changed one is the
        # author's new rating. On «Авто» its default 3 means nothing.
        route.difficulty_manual = payload.difficulty


async def _owned_editable_route(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
    allowed: frozenset[str] = _EDITABLE_ROUTE_STATUSES,
    allow_coauthors: bool = False,
) -> Route:
    """The route ``owner_user_id`` may edit. With ``allow_coauthors`` a
    co-author may too (spec 11c, D7); deleting and withdrawing stay the
    owner's."""
    route = await session.get(Route, route_id)
    if (
        route is None
        or route.source not in {"user_created", "generated"}
        # An edit is reached through the route it belongs to, never by id.
        or route.revision_of_route_id is not None
    ):
        raise AppError(code="route_not_found", message="Route not found", status_code=404)
    if route.owner_user_id != owner_user_id and not (
        allow_coauthors and await coauthors.role_on(session, route, owner_user_id) == "coauthor"
    ):
        raise AppError(code="route_not_found", message="Route not found", status_code=404)
    if route.publication_status not in allowed:
        raise AppError(
            code="route_not_editable",
            message="Route cannot be edited in its current status",
            status_code=409,
        )
    return route


async def _edit_target(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> tuple[Route, Route]:
    """The author's route and the row an edit of it writes to.

    For a published route that row is its edit (started as a copy when there
    is none yet); for anything else it is the route itself.
    """
    route = await _owned_editable_route(
        session, route_id=route_id, owner_user_id=owner_user_id, allow_coauthors=True
    )
    if route.publication_status != "published":
        return route, route
    return route, await ensure_revision(session, route, now=datetime.now(UTC))


def _draft_out(public: Route, edited: Route) -> UserRouteDraftOut:
    return UserRouteDraftOut(
        id=public.id,
        publication_status=type_cast(RoutePublicationStatus, public.publication_status),
        updated_at=edited.updated_at,
        revision_status=(
            None if edited is public else type_cast(RouteRevisionStatus, edited.publication_status)
        ),
    )


async def get_user_route_for_edit(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> UserRouteEditableOut:
    """The author's own route, in the shape the editor needs to resume.

    Pace, filters and difficulty are stored inside `accessibility` and are
    not part of the public payload, so the editor could previously only be
    resumed from the device that still held the local draft.
    """
    public = await _owned_editable_route(
        session,
        route_id=route_id,
        owner_user_id=owner_user_id,
        allow_coauthors=True,
    )
    # A published route with an edit in progress opens on the edit; reading
    # alone never starts one.
    revision = (
        await revision_of(session, public.id) if public.publication_status == "published" else None
    )
    route = revision or public
    # Places come back with their card data, so the editor can redraw the
    # stop list without a request per place.
    geom = cast(Place.location, Geometry)
    stop_rows = (
        await session.execute(
            select(Place, ST_X(geom), ST_Y(geom), RouteStop.note)
            .join(RouteStop, RouteStop.place_id == Place.id)
            .where(RouteStop.route_id == route.id)
            .order_by(RouteStop.position)
        )
    ).all()
    accessibility = route.accessibility if isinstance(route.accessibility, dict) else {}
    raw_filters = accessibility.get("filters")
    filters = (
        [item for item in raw_filters if isinstance(item, str)]
        if isinstance(raw_filters, list)
        else []
    )
    pace = accessibility.get("travel_pace")
    media = list(
        (
            await session.scalars(
                select(MediaAttachment)
                .where(
                    MediaAttachment.entity_type == "route",
                    MediaAttachment.entity_id == route.id,
                    MediaAttachment.status == "active",
                )
                .order_by(MediaAttachment.sort_order)
            )
        ).all()
    )
    return UserRouteEditableOut(
        id=public.id,
        publication_status=public.publication_status,  # type: ignore[arg-type]
        revision_status=(
            None
            if revision is None
            else type_cast(RouteRevisionStatus, revision.publication_status)
        ),
        name=route.name,
        description=route.description or "",
        places=[
            UserRouteEditablePlaceOut(
                id=place.id,
                name=place.name,
                subtitle=place.short_description or "",
                lat=lat,
                lng=lng,
                note=note,
                author_point_kind=place.author_point_kind if place.author_route_id else None,
            )
            for place, lng, lat, note in stop_rows
        ],
        filters=filters,
        pace=pace if pace in {"calm", "moderate", "active"} else "calm",
        # The shown level: what an older editor sends back unchanged (D15).
        difficulty=route.difficulty_level or 3,
        difficulty_manual=route.difficulty_manual is not None
        and route.difficulty_manual_by == "author",
        difficulty_auto=route.difficulty_auto,
        difficulty_breakdown=(
            accessibility.get("difficulty")
            if isinstance(accessibility.get("difficulty"), dict)
            else None
        ),
        rejection_reason=author_rejection_text(route),
        media=[
            UserRouteMediaOut(
                id=item.id,
                public_path=item.public_path,
                kind="video" if str(item.content_type or "").startswith("video/") else "image",
                position=item.sort_order,
            )
            for item in media
        ],
        updated_at=route.updated_at,
        day_breaks=[UUID(value) for value in route.day_breaks or [] if _is_uuid(value)],
        my_role="owner" if public.owner_user_id == owner_user_id else "coauthor",
        owner_user_id=public.owner_user_id,
        owner_consented=public.owner_consented_at is not None,
        coauthors=(
            await coauthors.coauthors_out(session, [public.id], states=coauthors.ACTIVE)
        ).get(public.id, []),
    )


def _is_uuid(value: object) -> bool:
    try:
        UUID(str(value))
    except ValueError:
        return False
    return True


_DRAFT_CLOCK_TOLERANCE = timedelta(milliseconds=5)


def _reject_stale_draft_save(route: Route, expected_updated_at: datetime | None) -> None:
    """Refuse to overwrite a draft that changed after the caller last saw it.

    Compared with a few milliseconds of slack: the client echoes the timestamp
    the server sent, and it may lose sub-millisecond digits on the way.
    """

    if expected_updated_at is None:
        return
    seen = (
        expected_updated_at
        if expected_updated_at.tzinfo is not None
        else expected_updated_at.replace(tzinfo=UTC)
    )
    if route.updated_at > seen + _DRAFT_CLOCK_TOLERANCE:
        raise AppError(
            code="draft_conflict",
            message="The draft was changed on another device",
            status_code=409,
            details={"updated_at": route.updated_at.isoformat()},
        )


async def _default_region_id(session: AsyncSession) -> UUID:
    """The region of a route made only of the author's own points: Crimea."""
    region_id = await session.scalar(
        select(Region.id).order_by((Region.slug == "crimea").desc(), Region.created_at).limit(1)
    )
    if region_id is None:
        raise AppError(code="invalid_route_region", message="No region", status_code=400)
    return region_id


async def _save_author_points(
    session: AsyncSession,
    *,
    payload: UserRouteDraftIn,
    route_id: UUID,
    region_id: UUID,
    now: datetime,
) -> list[Place]:
    """Creates or updates the author's own points of [route_id] (BACKEND-43).

    Each is a ``route_only`` place of this route: the catalogue never lists
    it. An id that belongs to another place or route is refused.
    """
    saved: list[Place] = []
    for point in payload.author_points:
        place = await session.get(Place, point.id)
        location = WKTElement(f"POINT({point.lng} {point.lat})", srid=4326)
        if place is None:
            place = Place(
                id=point.id,
                region_id=region_id,
                name=point.name,
                slug=f"author-{point.id.hex}",
                location=location,
                publication_status="route_only",
                author_route_id=route_id,
                author_point_kind=point.kind,
                source_name="author_point",
                created_at=now,
                updated_at=now,
            )
            session.add(place)
        elif place.author_route_id != route_id or place.publication_status != "route_only":
            raise AppError(
                code="invalid_route_place",
                message="One or more route places are unavailable",
                status_code=400,
            )
        else:
            place.name = point.name
            place.location = location
            place.author_point_kind = point.kind
            place.updated_at = now
        saved.append(place)
    await session.flush()
    return saved


async def save_user_route_draft(
    session: AsyncSession,
    *,
    owner_user_id: UUID,
    payload: UserRouteDraftIn,
    redis: Redis | None = None,
) -> UserRouteDraftOut:
    # The author's own points come as data, not from the catalogue (BACKEND-43).
    author_ids = {point.id for point in payload.author_points}
    catalog_ids = [place_id for place_id in payload.place_ids if place_id not in author_ids]
    places = list(
        (
            await session.scalars(
                select(Place).where(
                    Place.id.in_(catalog_ids),
                    Place.publication_status == "published",
                )
            )
        ).all()
    )
    place_by_id = {place.id: place for place in places}
    if len(place_by_id) != len(catalog_ids):
        raise AppError(
            code="invalid_route_place",
            message="One or more route places are unavailable",
            status_code=400,
        )
    region_ids = {place.region_id for place in places}
    if len(region_ids) > 1:
        raise AppError(
            code="invalid_route_region",
            message="All route places must belong to one region",
            status_code=400,
        )
    region_id = next(iter(region_ids)) if region_ids else await _default_region_id(session)

    now = datetime.now(UTC)
    previous_notes: dict[UUID, str] = {}
    route_key = payload.route_id
    if route_key is None and payload.client_draft_id is not None:
        # A retry after a lost response: reuse the draft this key already made.
        route_key = await session.scalar(
            select(Route.id).where(
                Route.owner_user_id == owner_user_id,
                Route.client_draft_id == payload.client_draft_id,
                Route.publication_status != "deleted",
            )
        )
    if route_key is None:
        route_id = uuid4()
        route = Route(
            client_draft_id=payload.client_draft_id,
            id=route_id,
            region_id=region_id,
            owner_user_id=owner_user_id,
            name=payload.name,
            slug=f"user-{route_id.hex}",
            source="user_created",
            visibility="private",
            lifecycle_status="draft",
            publication_status="draft",
            freshness_status="unknown",
            created_at=now,
            updated_at=now,
        )
        session.add(route)
        try:
            await session.flush()
        except IntegrityError as exc:
            # Two saves with the same key raced; the other one wins and the
            # caller retries, finding the draft it created.
            await session.rollback()
            raise AppError(
                code="draft_busy",
                message="The draft is being saved, try again",
                status_code=409,
            ) from exc
        previous_status = "draft"
        public = route
    else:
        public, route = await _edit_target(
            session,
            route_id=route_key,
            owner_user_id=owner_user_id,
        )
        _reject_stale_draft_save(route, payload.expected_updated_at)
        existing_stop_rows = (
            await session.execute(
                select(RouteStop.place_id, RouteStop.note)
                .where(RouteStop.route_id == route.id)
                .order_by(RouteStop.position)
            )
        ).all()
        existing_place_ids = [row.place_id for row in existing_stop_rows]
        # Notes ride along by place when an older app does not send them.
        previous_notes = {
            row.place_id: row.note for row in existing_stop_rows if row.note is not None
        }
        existing_acc = route.accessibility if isinstance(route.accessibility, dict) else {}
        existing_author_places = (
            {
                row.Place.id: row
                for row in (
                    await session.execute(
                        select(
                            Place,
                            ST_Y(cast(Place.location, Geometry)).label("lat"),
                            ST_X(cast(Place.location, Geometry)).label("lng"),
                        ).where(Place.id.in_(author_ids))
                    )
                ).all()
            }
            if author_ids
            else {}
        )
        author_points_unchanged = all(
            (existing := existing_author_places.get(point.id)) is not None
            and existing.Place.author_route_id == public.id
            and existing.Place.publication_status == "route_only"
            and existing.Place.name == point.name
            and existing.Place.author_point_kind == point.kind
            and existing.lat == point.lat
            and existing.lng == point.lng
            for point in payload.author_points
        )
        next_notes = payload.stop_notes if payload.stop_notes is not None else previous_notes
        next_day_breaks = (
            ([str(pid) for pid in payload.day_breaks] or None)
            if payload.day_breaks is not None
            else route.day_breaks
        )
        difficulty_unchanged = bool(payload.difficulty_manual) == bool(
            route.difficulty_manual
        ) and (not payload.difficulty_manual or payload.difficulty == route.difficulty_level)
        content_unchanged = (
            route.name == payload.name
            and (route.description or "") == (payload.description or "")
            and existing_place_ids == list(payload.place_ids)
            and existing_acc.get("travel_pace", "calm") == payload.pace
            and list(existing_acc.get("filters") or []) == list(payload.filters)
            and next_day_breaks == route.day_breaks
            and next_notes == previous_notes
            and difficulty_unchanged
            and author_points_unchanged
        )
        if not content_unchanged:
            # Every author agrees to the version that is sent (spec 11c, D7).
            await coauthors.reset_consents(session, public)
        # «Сохранить» on an edit is a draft of the version: it goes to the
        # moderator only when the author sends it, and saving again takes a
        # waiting edit back out of the queue (D17).
        previous_status = "draft" if route is not public else route.publication_status
        await session.execute(delete(RouteStop).where(RouteStop.route_id == route.id))

    route.region_id = region_id
    places.extend(
        await _save_author_points(
            session, payload=payload, route_id=public.id, region_id=region_id, now=now
        )
    )
    route.name = payload.name
    route.short_description = payload.description[:240] or None
    route.description = payload.description or None
    route.visibility = "private"
    route.lifecycle_status = "draft"
    # A route waiting for review stays in the queue when its author fixes
    # something in it. A published one never gets here: its edit does.
    route.publication_status = "pending_review" if previous_status == "pending_review" else "draft"
    shown_before = route.difficulty_level
    _take_manual_difficulty(route, payload, shown_before=shown_before)
    # The author's «На машине» tag drives the route, with walks to what a car
    # cannot reach (spec 14b); anything else is walked, as before.
    driven = CAR_TAG in payload.filters
    route_mode: TransportMode = "car" if driven else "walk"
    route.transport_mode = "car" if driven else "walking"
    route.suitable_for_children = "С детьми" in payload.filters
    if payload.day_breaks is not None:
        # Empty is «split by the norms again»; kept by place (spec 14a).
        route.day_breaks = [str(place_id) for place_id in payload.day_breaks] or None
        route.days_manual = bool(payload.day_breaks)
    accessibility: dict[str, Any] = {
        "travel_pace": payload.pace,
        "filters": payload.filters,
    }
    # Road geometry is computed once and read from the database ever after:
    # opening a route redraws it without spending a routing call, and the
    # static map endpoint needs it to draw anything but straight lines.
    #
    # Only when the points actually changed, though. Renaming a route or
    # fixing a typo in its description used to wait on an external routing
    # call for a line that was already correct, which is most of what made
    # saving feel slow (reported 2026-09-08).
    stops_key = [str(place_id) for place_id in payload.place_ids]
    previous_routing = (
        route.accessibility.get("routing") if isinstance(route.accessibility, dict) else None
    )
    unchanged = (
        isinstance(previous_routing, dict)
        and previous_routing.get("place_ids") == stops_key
        and previous_routing.get("transport_mode", "walk") == route_mode
        and route.geometry is not None
    )
    if isinstance(route.accessibility, dict) and "terrain" in route.accessibility:
        # The ground fetched for these stops; the terrain job fetches it
        # again when they change (spec 17, D20).
        accessibility["terrain"] = route.accessibility["terrain"]
    if unchanged:
        accessibility["routing"] = previous_routing
    else:
        # The «Море» tag follows the stops (BACKEND-19); an editor's fix in
        # the admin holds until the author changes the stops again.
        route.is_seaside = await stops_are_seaside(session, payload.place_ids)
        routed = await _route_geometry_for_places(
            session,
            places=places,
            place_ids=payload.place_ids,
            redis=redis,
            transport_mode=route_mode,
        )
        if routed is not None:
            geometry_wkt, routing_meta = routed
            route.geometry = WKTElement(geometry_wkt, srid=4326)
            accessibility["routing"] = {
                **routing_meta,
                "place_ids": stops_key,
                "transport_mode": route_mode,
            }
    route.accessibility = accessibility
    route.updated_at = now

    notes = payload.stop_notes if payload.stop_notes is not None else previous_notes
    for position, place_id in enumerate(payload.place_ids, start=1):
        session.add(
            RouteStop(
                id=uuid4(),
                route_id=route.id,
                place_id=place_id,
                note=notes.get(place_id),
                position=position,
                # An author's point never pays or counts towards the 70%
                # (spec 15, D18).
                is_optional=place_id in author_ids,
                created_at=now,
                updated_at=now,
            )
        )
    await session.flush()
    # The stops are new rows: rebuild days and segments now, keeping the
    # author's day boundaries by place (spec 14a).
    await refresh_route_structure(session, route)
    if route.publication_status == "pending_review":
        # Still in the queue after a fix: the moderator gets what was
        # checked, and a version that would not pass leaves the queue
        # until the author sends it again and sees why (BACKEND-41).
        report = await check_route_for_review(session, route, reroute=False)
        if not report.passed:
            route.publication_status = "draft"
    if (
        payload.difficulty_manual is True
        and route.difficulty_manual is not None
        and route.difficulty_auto is not None
        and route.difficulty_manual < lowest_manual_level(route.difficulty_auto)
    ):
        # Nothing is saved: the author sees the estimate and why (D9).
        raise AppError(
            code="difficulty_below_estimate",
            message=(
                f"Сложность не может быть ниже {lowest_manual_level(route.difficulty_auto)}: "
                f"по расчёту маршрут {route.difficulty_auto} из 5"
            ),
            status_code=422,
            details={
                "estimate": route.difficulty_auto,
                "lowest": lowest_manual_level(route.difficulty_auto),
                "breakdown": (route.accessibility or {}).get("difficulty"),
            },
        )
    await session.commit()
    await session.refresh(route)
    if public is not route:
        await session.refresh(public)
    return _draft_out(public, route)


async def submit_user_route(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> UserRouteDraftOut:
    # Narrower than editing: a route already queued has nothing to submit.
    # For a published route it is the edit that is sent (spec 15, D17).
    public = await _owned_editable_route(
        session,
        route_id=route_id,
        owner_user_id=owner_user_id,
        allowed=frozenset({"draft", "rejected", "published"}),
        allow_coauthors=True,
    )
    route = public
    if public.publication_status == "published":
        revision = await revision_of(session, public.id)
        if revision is None or revision.publication_status not in {"draft", "rejected"}:
            raise AppError(
                code="route_not_editable",
                message="There is no edit of this route to send",
                status_code=409,
            )
        route = revision
    media_count = int(
        await session.scalar(
            select(func.count()).where(
                MediaAttachment.entity_type == "route",
                MediaAttachment.entity_id == route.id,
                MediaAttachment.status == "active",
            )
        )
        or 0
    )
    stops_count = int(
        await session.scalar(select(func.count()).where(RouteStop.route_id == route.id)) or 0
    )
    if media_count == 0:
        raise AppError(
            code="route_media_required",
            message="Добавьте хотя бы одно фото или видео маршрута",
            status_code=400,
        )
    if stops_count < 2:
        raise AppError(
            code="route_points_required",
            message="Укажите старт и финиш маршрута",
            status_code=400,
        )
    # Length, time, the line and the region (BACKEND-41). The report goes
    # with the route to the moderator.
    report = await check_route_for_review(session, route)
    if not report.passed:
        await session.commit()
        first = report.blockers[0]
        raise AppError(
            code=first.code,
            message=first.message,
            status_code=400,
            details={"problems": [{"code": p.code, "message": p.message} for p in report.blockers]},
        )
    # «Опубликовать» is each author's consent; with co-authors the route
    # waits until all of them gave it to this version (spec 11c, D7).
    await coauthors.record_consent(session, public, owner_user_id)
    if not await coauthors.everyone_consented(session, public):
        await session.commit()
        await session.refresh(public)
        out = _draft_out(public, route)
        out.awaiting_coauthors = True
        return out
    route.publication_status = "pending_review"
    # The author answered the moderator's note by sending the route again.
    route.rejection_reason = None
    route.moderator_note = None
    route.visibility = "private"
    route.lifecycle_status = "draft"
    route.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(route)
    if public is not route:
        await session.refresh(public)
    return _draft_out(public, route)


async def discard_user_route_revision(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> None:
    """«Отменить правку»: the published route stays as it is."""
    route = await _owned_editable_route(
        session,
        route_id=route_id,
        owner_user_id=owner_user_id,
        allowed=frozenset({"published"}),
    )
    revision = await revision_of(session, route.id)
    if revision is not None:
        await retire_revision(session, revision, now=datetime.now(UTC))
    await session.commit()


async def discard_user_route_draft(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> None:
    route = await _owned_editable_route(
        session,
        route_id=route_id,
        owner_user_id=owner_user_id,
    )
    now = datetime.now(UTC)
    revision = await revision_of(session, route.id)
    if revision is not None:
        await retire_revision(session, revision, now=now)
    route.publication_status = "deleted"
    route.lifecycle_status = "archived"
    route.visibility = "private"
    route.updated_at = now
    await session.execute(
        update(MediaAttachment)
        .where(
            MediaAttachment.entity_type == "route",
            MediaAttachment.entity_id == route_id,
            MediaAttachment.status == "active",
        )
        .values(status="archived", updated_at=now)
    )
    await _cancel_companion_groups(session, route.id)
    await session.commit()


async def _cancel_companion_groups(session: AsyncSession, route_id: UUID) -> None:
    """Groups gathering for a route that leaves the catalogue are off (11b D13)."""
    from tourism_backend.modules.companions.application.groups import cancel_groups_for_route

    await cancel_groups_for_route(session, route_id)


async def withdraw_user_route(
    session: AsyncSession,
    *,
    route_id: UUID,
    owner_user_id: UUID,
) -> UserRouteDraftOut:
    route = await session.get(Route, route_id)
    if (
        route is None
        or route.owner_user_id != owner_user_id
        or route.source not in {"user_created", "generated"}
        or route.revision_of_route_id is not None
    ):
        raise AppError(code="route_not_found", message="Route not found", status_code=404)
    if route.publication_status not in {"pending_review", "published"}:
        raise AppError(
            code="route_not_withdrawable",
            message="Route cannot be withdrawn in its current status",
            status_code=409,
        )
    now = datetime.now(UTC)
    revision = await revision_of(session, route.id)
    if revision is not None:
        # The route leaves the catalogue and becomes a plain draft, so the
        # author's latest edit simply becomes that draft: it will be reviewed
        # as a whole before the route is published again.
        await apply_revision(session, revision, now=now)
    route.publication_status = "draft"
    route.visibility = "private"
    route.lifecycle_status = "draft"
    route.updated_at = now
    await _cancel_companion_groups(session, route.id)
    await session.commit()
    await session.refresh(route)
    return _draft_out(route, route)


async def check_route_for_review(
    session: AsyncSession,
    route: Route,
    *,
    reroute: bool = True,
) -> SubmitReport:
    """Run the submission checks on [route] and keep the report on it.

    With ``reroute`` a straight line is routed once more first: the router
    may have been down when the draft was saved, and its straight line sits
    in the cache for a day, so this goes past the cache.
    """
    settings = get_settings()
    real_router = settings.routing_provider != "stub"
    geom = cast(Place.location, Geometry)
    stop_rows = (
        await session.execute(
            select(Place, ST_X(geom), ST_Y(geom))
            .join(RouteStop, RouteStop.place_id == Place.id)
            .where(RouteStop.route_id == route.id)
            .order_by(RouteStop.position)
        )
    ).all()
    has_author_points = any(row[0].author_route_id is not None for row in stop_rows)

    def routing_meta() -> dict[str, Any]:
        access = route.accessibility if isinstance(route.accessibility, dict) else {}
        meta = access.get("routing")
        return meta if isinstance(meta, dict) else {}

    def drawn() -> bool:
        return route.geometry is not None and routing_meta().get("synthetic") is False

    transport: Literal["walk", "car"] = "car" if route.transport_mode == "car" else "walk"
    if reroute and not drawn() and (real_router or has_author_points) and len(stop_rows) >= 2:
        places = [row[0] for row in stop_rows]
        routed = await _route_geometry_for_places(
            session,
            places=places,
            place_ids=[place.id for place in places],
            redis=None,
            transport_mode=transport,
        )
        if routed is not None and routed[1].get("synthetic") is False:
            geometry_wkt, meta = routed
            route.geometry = WKTElement(geometry_wkt, srid=4326)
            route.accessibility = {
                **(route.accessibility or {}),
                "routing": {
                    **meta,
                    "place_ids": [str(place.id) for place in places],
                    "transport_mode": transport,
                },
            }
            await session.flush()
            await refresh_route_structure(session, route)

    meta = routing_meta()

    def _int(key: str) -> int | None:
        value = meta.get(key)
        return int(value) if isinstance(value, int | float) else None

    day_count = int(
        await session.scalar(
            select(func.count()).select_from(RouteDay).where(RouteDay.route_id == route.id)
        )
        or 0
    )
    report = check_submission(
        SubmitFacts(
            transport=transport,
            distance_meters=_int("distance_meters"),
            movement_seconds=_int("movement_duration_seconds"),
            elevation_gain_meters=_int("elevation_gain_meters"),
            day_count=day_count,
            line_drawn=drawn(),
            real_router=real_router,
            has_author_points=has_author_points,
            region_count=len({row[0].region_id for row in stop_rows}),
            stop_points=[
                (float(lng), float(lat))
                for _place, lng, lat in stop_rows
                if lng is not None and lat is not None
            ],
            difficulty_level=route.difficulty_level,
            router_warnings=[str(code) for code in meta.get("warnings") or []],
            road_types=[str(kind) for kind in meta.get("road_types") or []],
        )
    )
    route.accessibility = {
        **(route.accessibility or {}),
        "submit_check": report.as_json(checked_at=datetime.now(UTC)),
    }
    await session.flush()
    return report
