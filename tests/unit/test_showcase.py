import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from tourism_backend.api.errors import AppError
from tourism_backend.modules.admin.presentation.showcase import (
    guard_assessment,
    validate_assessment,
)
from tourism_backend.modules.geography.infrastructure.models import Region
from tourism_backend.modules.places.application.service import list_places
from tourism_backend.modules.places.application.showcase import (
    place_cover_url,
    route_cover_url,
    showcase_order,
)
from tourism_backend.modules.places.application.showcase_import import (
    import_assessments,
    load_assessments,
)
from tourism_backend.modules.places.infrastructure.models import Place, PlaceImage
from tourism_backend.modules.routes.application.route_catalog import list_routes
from tourism_backend.modules.routes.infrastructure.models import Route, RouteStop


@pytest.fixture
async def session():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
        await session.rollback()
    await engine.dispose()


async def seed(session, model, name, scenery=None, photo=None, cover=True):
    region = await session.scalar(select(Region.id).limit(1))
    key = uuid4()
    values = {
        "id": key,
        "region_id": region,
        "name": name,
        "slug": key.hex,
        "scenery_score": scenery,
        "photo_quality_score": photo,
        "showcase_cover_url": f"/media/{key}.jpg",
        "showcase_review_note": "Editor, date, sources",
    }
    if model is Place:
        values.update(location="SRID=4326;POINT(34 44)", publication_status="published")
    else:
        values.update(
            source="editorial",
            visibility="public",
            lifecycle_status="active",
            publication_status="published",
        )
    entity = model(**values)
    session.add(entity)
    await session.flush()
    if cover:
        place = entity if model is Place else await seed(session, Place, "stop", cover=False)
        image = PlaceImage(
            id=uuid4(),
            place_id=place.id,
            source_url=values["showcase_cover_url"],
            status="active",
            is_cover=True,
            kind="photo",
        )
        session.add(image)
        if model is Route:
            session.add(RouteStop(route_id=key, place_id=place.id, position=1))
    await session.flush()
    return entity


@pytest.mark.parametrize(
    ("model", "cover_fn"), [(Place, place_cover_url), (Route, route_cover_url)]
)
async def test_weighted_ranking_cover_invalidation_ties_pagination(session, model, cover_fn):
    a = await seed(session, model, "A ordinary")
    b = await seed(session, model, "B photo", 2, 5)
    c = await seed(session, model, "C scenery", 5, 2)
    d = await seed(session, model, "D no cover", 5, 5, cover=False)
    e = await seed(session, model, "E partial", 5, None)
    ids = [x.id for x in [a, b, c, d, e]]
    stmt = (
        select(model.id)
        .where(model.id.in_(ids))
        .order_by(*showcase_order(model, cover_fn()), model.name, model.id)
    )
    assert list(await session.scalars(stmt)) == [c.id, b.id, a.id, d.id, e.id]
    assert list(await session.scalars(stmt.limit(2).offset(1))) == [b.id, a.id]
    c.showcase_cover_url = "/obsolete.jpg"
    await session.flush()
    assert list(await session.scalars(stmt)) == [b.id, a.id, c.id, d.id, e.id]
    c.showcase_cover_url = b.showcase_cover_url  # unrelated card's photo does not qualify
    assert list(await session.scalars(stmt)) == [b.id, a.id, c.id, d.id, e.id]


async def test_place_catalog_filters_and_manual_sort(session):
    token = uuid4().hex
    a = await seed(session, Place, token + "A", 1, 1)
    b = await seed(session, Place, token + "B", 5, 5)
    hidden = await seed(session, Place, token + "C", 5, 5)
    hidden.publication_status = "draft"
    a.popularity = 100
    kwargs = {
        "region_slug": None,
        "locality_slug": None,
        "category": None,
        "q": token,
        "difficulty": None,
        "payment_status": None,
        "is_suitable_for_children": None,
        "is_suitable_for_pets": None,
        "season": None,
        "temporary_closure_status": None,
        "limit": 1,
        "offset": 0,
    }
    out = await list_places(session, **kwargs)
    assert out.total == 2
    assert out.items[0].id == b.id
    for sort in ["name_asc", "popular"]:
        out = await list_places(session, **kwargs, sort=sort)
        assert out.items[0].id == a.id
    kwargs["offset"] = 1
    assert (await list_places(session, **kwargs)).items[0].id == a.id


async def test_route_catalog_private_draft_unpublished_stops_and_manual(session):
    token = uuid4().hex
    a = await seed(session, Route, token + "A", 1, 1)
    b = await seed(session, Route, token + "B", 5, 5)
    private = await seed(session, Route, token + "C", 5, 5)
    private.visibility = "private"
    draft = await seed(session, Route, token + "D", 5, 5)
    draft.publication_status = "draft"
    bad = await seed(session, Route, token + "E", 5, 5)
    stop = await session.scalar(
        select(Place)
        .join(RouteStop, RouteStop.place_id == Place.id)
        .where(RouteStop.route_id == bad.id)
    )
    stop.publication_status = "draft"
    a.popularity = 100
    kwargs = {
        "region_slug": None,
        "place_id": None,
        "transport_mode": None,
        "difficulty": None,
        "q": token,
        "source": None,
        "sort": "default",
        "seaside": None,
        "limit": 1,
        "offset": 0,
    }
    out = await list_routes(session, **kwargs)
    assert out.total == 2
    assert out.items[0].id == b.id
    assert out.items[0].cover_image_url == b.showcase_cover_url
    kwargs["sort"] = "popular"
    assert (await list_routes(session, **kwargs)).items[0].id == a.id


async def test_import_dryrun_idempotent_private_cover_mismatch(session):
    p = await seed(session, Place, "import")
    raw = {
        "entity_type": "place",
        "id": str(p.id),
        "scenery_score": 4.0,
        "photo_quality_score": 3.0,
        "showcase_cover_url": p.showcase_cover_url,
        "showcase_review_note": "Editor/date/actual sources",
    }
    rows = load_assessments(json.dumps([raw]))
    assert await import_assessments(session, rows) == 1
    assert p.scenery_score is None
    assert await import_assessments(session, rows, apply=True) == 1
    assert await import_assessments(session, rows, apply=True) == 0
    rows[0].showcase_cover_url = "/wrong.jpg"
    with pytest.raises(ValueError, match="Cover mismatch"):
        await import_assessments(session, rows, apply=True)
    p.publication_status = "draft"
    with pytest.raises(ValueError, match="Not a public"):
        await import_assessments(session, rows, apply=True)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 5.1, True])
def test_assessment_rejects_bad_scores(value):
    with pytest.raises(ValueError, match="finite"):
        validate_assessment({"scenery_score": value})
    raw = {
        "entity_type": "place",
        "id": str(uuid4()),
        "scenery_score": value,
        "photo_quality_score": 3,
        "showcase_cover_url": "/photo",
        "showcase_review_note": "Editor",
    }
    with pytest.raises((ValueError, ValidationError)):
        load_assessments(json.dumps([raw]))


@pytest.mark.parametrize("role", ["admin", "editor", "moderator", "support", "ops"])
def test_admin_assessment_roles(role):
    request = Request({"type": "http", "session": {}})
    request.state.admin_roles = [role]
    data = {
        "scenery_score": 4.0,
        "photo_quality_score": 3.0,
        "showcase_cover_url": "/cover",
        "showcase_review_note": "Editor/date",
    }
    if role in {"admin", "editor"}:
        guard_assessment(data, SimpleNamespace(), request)
    else:
        with pytest.raises(AppError):
            guard_assessment(data, SimpleNamespace(), request)


@pytest.mark.parametrize("model", [Place, Route])
async def test_db_rejects_score_out_of_bounds(session, model):
    p = await seed(session, model, "bounds")
    async with session.begin_nested():
        p.scenery_score = 5.1
        with pytest.raises(IntegrityError):
            await session.flush()


async def test_selected_route_cover_sources_and_private_chosen_photo(session):
    from tourism_backend.modules.media.infrastructure.models import MediaAttachment

    route = await seed(session, Route, "source order", 5, 5)
    fallback = route.showcase_cover_url
    chosen_place = await seed(session, Place, "chosen photo", cover=True)
    image = await session.scalar(select(PlaceImage).where(PlaceImage.place_id == chosen_place.id))
    route.cover_place_image_id = image.id
    assert (
        await session.scalar(select(route_cover_url()).where(Route.id == route.id))
        == chosen_place.showcase_cover_url
    )
    chosen_place.publication_status = "draft"
    assert await session.scalar(select(route_cover_url()).where(Route.id == route.id)) == fallback
    chosen_place.publication_status = "route_only"
    chosen_place.author_route_id = route.id
    session.add(RouteStop(route_id=route.id, place_id=chosen_place.id, position=2))
    assert (
        await session.scalar(select(route_cover_url()).where(Route.id == route.id))
        == chosen_place.showcase_cover_url
    )
    # Public user upload supersedes both selected place image and earliest stop.
    attachment = MediaAttachment(
        id=uuid4(),
        entity_type="route",
        entity_id=route.id,
        role="cover",
        status="active",
        public_path="/direct.webp",
        storage_key="test",
        content_type="image/webp",
        byte_size=10,
    )
    session.add(attachment)
    await session.flush()
    assert (
        await session.scalar(select(route_cover_url()).where(Route.id == route.id))
        == "/direct.webp"
    )
    attachment.status = "archived"
    assert (
        await session.scalar(select(route_cover_url()).where(Route.id == route.id))
        == chosen_place.showcase_cover_url
    )


async def test_equal_scores_and_names_have_stable_id_tiebreak(session):
    a = await seed(session, Place, "same", 4, 4)
    b = await seed(session, Place, "same", 4, 4)
    stmt = (
        select(Place.id)
        .where(Place.id.in_([a.id, b.id]))
        .order_by(*showcase_order(Place, place_cover_url()), Place.name, Place.id)
    )
    assert list(await session.scalars(stmt)) == sorted([a.id, b.id])


async def test_import_transaction_rolls_back_earlier_rows_on_later_mismatch(session):
    p = await seed(session, Place, "atomic")
    q = await seed(session, Place, "mismatch")

    def row(entity, url):
        return {
            "entity_type": "place",
            "id": str(entity.id),
            "scenery_score": 4.0,
            "photo_quality_score": 3.0,
            "showcase_cover_url": url,
            "showcase_review_note": "Editor/date/sources",
        }

    rows = load_assessments(json.dumps([row(p, p.showcase_cover_url), row(q, "/wrong")]))
    with pytest.raises(ValueError, match="Cover mismatch"):
        async with session.begin_nested():
            await import_assessments(session, rows, apply=True)
    await session.refresh(p)
    assert p.scenery_score is None


async def test_user_route_revision_does_not_copy_editorial_assessments(session):
    from tourism_backend.modules.routes.application.route_revisions import _copy_content

    source = await seed(session, Route, "source", 5, 5)
    target = await seed(session, Route, "target", 2, 2)
    target.showcase_review_note = "New editorial check"
    target.showcase_cover_url = "/latest-editor-cover"
    await _copy_content(session, source, target)
    assert target.scenery_score == 2
    assert target.photo_quality_score == 2
    assert target.showcase_review_note == "New editorial check"
    assert target.showcase_cover_url == "/latest-editor-cover"


async def test_catalog_page_hydration_uses_fixed_number_of_queries(session):
    from sqlalchemy import event

    token = uuid4().hex
    for index in range(5):
        await seed(session, Place, f"{token}-{index}", 4, 4)
    kwargs = {
        "region_slug": None,
        "locality_slug": None,
        "category": None,
        "q": token,
        "difficulty": None,
        "payment_status": None,
        "is_suitable_for_children": None,
        "is_suitable_for_pets": None,
        "season": None,
        "temporary_closure_status": None,
        "offset": 0,
    }
    statements = []

    def capture(*args):
        statements.append(args[2])

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        one = await list_places(session, limit=1, **kwargs)
        one_count = len(statements)
        statements.clear()
        many = await list_places(session, limit=5, **kwargs)
        assert len(one.items) == 1
        assert len(many.items) == 5
        assert len(statements) == one_count
        assert many.total == 5
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_manifest_apply_requires_exact_reviewed_bytes():
    from tourism_backend.modules.places.application.showcase_import import verified_manifest

    rows, digest = verified_manifest(b"[]")
    assert rows == []
    assert verified_manifest(b"[]", apply=True, expected_sha256=digest) == ([], digest)
    with pytest.raises(ValueError, match="expected-sha256"):
        verified_manifest(b"[]", apply=True)
    with pytest.raises(ValueError, match="expected-sha256"):
        verified_manifest(b"[ ]", apply=True, expected_sha256=digest)


async def test_category_matching_code_and_slug_does_not_duplicate_page_or_total(session):
    from tourism_backend.modules.places.infrastructure.models import Category, PlaceCategory

    token = uuid4().hex
    place = await seed(session, Place, token, 4, 4)
    code_match = Category(id=uuid4(), code=token, slug=f"a-{token}", name="code match")
    slug_match = Category(id=uuid4(), code=f"b-{token}", slug=token, name="slug match")
    session.add_all([code_match, slug_match])
    await session.flush()
    session.add_all(
        [
            PlaceCategory(place_id=place.id, category_id=category.id)
            for category in [code_match, slug_match]
        ]
    )
    out = await list_places(
        session,
        region_slug=None,
        locality_slug=None,
        category=token,
        q=token,
        difficulty=None,
        payment_status=None,
        is_suitable_for_children=None,
        is_suitable_for_pets=None,
        season=None,
        temporary_closure_status=None,
        limit=1,
        offset=0,
    )
    assert out.total == 1
    assert [item.id for item in out.items] == [place.id]


async def test_owner_organiser_keeps_alphabetical_order(session):
    from tourism_backend.modules.routes.application.route_catalog import list_routes_for_owner

    owner_id = uuid4()
    a = await seed(session, Route, "A owner route", 1, 1)
    b = await seed(session, Route, "B owner route", 5, 5)
    for route in [a, b]:
        route.owner_user_id = owner_id
        route.source = "user_created"
    out = await list_routes_for_owner(session, owner_user_id=owner_id, limit=1, offset=0)
    assert out.total == 2
    assert out.items[0].id == a.id
    out = await list_routes_for_owner(session, owner_user_id=owner_id, limit=1, offset=1)
    assert out.items[0].id == b.id
