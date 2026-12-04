"""Editorial showcase ordering and the exact real catalogue cover sources."""

from sqlalchemy import ColumnElement, Select, and_, case, func, or_, select

from tourism_backend.modules.media.infrastructure.models import MediaAttachment
from tourism_backend.modules.places.infrastructure.models import Place, PlaceImage
from tourism_backend.modules.routes.infrastructure.models import Route, RouteStop


def _images() -> Select[tuple[str]]:
    url = func.coalesce(MediaAttachment.public_path, PlaceImage.source_url)
    return (
        select(url)
        .select_from(PlaceImage)
        .outerjoin(
            MediaAttachment,
            (MediaAttachment.id == PlaceImage.media_asset_id)
            & (MediaAttachment.status == "active"),
        )
        .where(PlaceImage.status == "active", func.length(func.trim(url)) > 0)
    )


def place_cover_url() -> ColumnElement[str]:
    return (
        _images()
        .where(PlaceImage.place_id == Place.id, PlaceImage.is_cover.is_(True))
        .order_by(PlaceImage.sort_order, PlaceImage.id)
        .limit(1)
        .correlate(Place)
        .scalar_subquery()
    )


def route_cover_url() -> ColumnElement[str]:
    direct = (
        select(MediaAttachment.public_path)
        .where(
            MediaAttachment.entity_type == "route",
            MediaAttachment.entity_id == Route.id,
            MediaAttachment.role == "cover",
            MediaAttachment.status == "active",
            func.length(func.trim(MediaAttachment.public_path)) > 0,
        )
        .order_by(MediaAttachment.sort_order, MediaAttachment.id)
        .limit(1)
        .correlate(Route)
        .scalar_subquery()
    )
    # Route-only photos belong exclusively to their own route.
    visible_place = or_(
        Place.publication_status == "published",
        and_(
            Place.publication_status == "route_only",
            Place.author_route_id == Route.id,
            select(RouteStop.id)
            .where(RouteStop.route_id == Route.id, RouteStop.place_id == Place.id)
            .correlate(Route, Place)
            .exists(),
        ),
    )
    chosen = (
        _images()
        .join(Place, Place.id == PlaceImage.place_id)
        .where(
            PlaceImage.id == Route.cover_place_image_id,
            visible_place,
        )
        .limit(1)
        .correlate(Route)
        .scalar_subquery()
    )
    stop = (
        _images()
        .join(Place, Place.id == PlaceImage.place_id)
        .join(RouteStop, RouteStop.place_id == Place.id)
        .where(
            RouteStop.route_id == Route.id,
            Place.publication_status == "published",
            PlaceImage.is_cover.is_(True),
        )
        .order_by(RouteStop.position, RouteStop.id, PlaceImage.sort_order, PlaceImage.id)
        .limit(1)
        .correlate(Route)
        .scalar_subquery()
    )
    return func.coalesce(direct, chosen, stop)


def showcase_order(model: type[Place] | type[Route], cover: ColumnElement[str]):  # type: ignore[no-untyped-def]
    reviewed = and_(
        model.scenery_score.is_not(None),
        model.photo_quality_score.is_not(None),
        model.showcase_cover_url == cover,
    )
    score = model.scenery_score * 0.6 + model.photo_quality_score * 0.4
    return (
        case((reviewed, 1), else_=0).desc(),
        case((reviewed, score), else_=None).desc().nulls_last(),
    )
