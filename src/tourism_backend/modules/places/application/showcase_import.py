"""Transactional, explicit editorial scores; no guessed assessments."""

import hashlib
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tourism_backend.modules.places.application.showcase import place_cover_url, route_cover_url
from tourism_backend.modules.places.infrastructure.models import Place
from tourism_backend.modules.routes.application.route_catalog import (
    _PUBLIC_CATALOG,
    _has_unpublished_stop,
)
from tourism_backend.modules.routes.infrastructure.models import Route


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    entity_type: Literal["place", "route"]
    id: UUID
    scenery_score: float = Field(ge=0, le=5)
    photo_quality_score: float = Field(ge=0, le=5)
    showcase_cover_url: str = Field(min_length=1)
    showcase_review_note: str = Field(min_length=1)


def load_assessments(raw: str) -> list[Assessment]:
    # JSON validation parses UUID strings while retaining strict scalar types.
    from pydantic import TypeAdapter

    rows = TypeAdapter(list[Assessment]).validate_json(raw)
    keys = [(row.entity_type, row.id) for row in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate entity assessment")
    if any(
        not row.showcase_review_note.strip() or not row.showcase_cover_url.strip() for row in rows
    ):
        raise ValueError("Cover URL and review provenance must not be blank")
    return rows


def verified_manifest(
    raw: bytes, *, apply: bool = False, expected_sha256: str | None = None
) -> tuple[list[Assessment], str]:
    """Bind --apply to the exact bytes previously inspected in a dry run."""
    digest = hashlib.sha256(raw).hexdigest()
    if apply and expected_sha256 != digest:
        raise ValueError("--apply requires matching --expected-sha256 from the reviewed dry run")
    return load_assessments(raw.decode("utf-8")), digest


async def import_assessments(
    session: AsyncSession, rows: list[Assessment], *, apply: bool = False
) -> int:
    changed = 0
    for row in rows:
        model = Place if row.entity_type == "place" else Route
        cover = place_cover_url() if model is Place else route_cover_url()
        stmt = select(model, cover).where(model.id == row.id)
        if model is Place:
            stmt = stmt.where(Place.publication_status == "published")
        else:
            stmt = stmt.where(*_PUBLIC_CATALOG, ~_has_unpublished_stop())
        result = (await session.execute(stmt.with_for_update(of=model))).one_or_none()
        if result is None:
            raise ValueError(f"Not a public catalogue {row.entity_type}: {row.id}")
        entity, current_cover = result
        if current_cover != row.showcase_cover_url:
            raise ValueError(f"Cover mismatch for {row.entity_type}: {row.id}")
        values = row.model_dump(exclude={"entity_type", "id"})
        if any(getattr(entity, key) != value for key, value in values.items()):
            changed += 1
            if apply:
                for key, value in values.items():
                    setattr(entity, key, value)
    return changed
