"""Editorial assessment fields, guarded independently of general moderation."""

import math
from typing import Any

from starlette.requests import Request
from wtforms.validators import NumberRange, Optional  # type: ignore[import-untyped]

from tourism_backend.api.errors import AppError
from tourism_backend.modules.admin.presentation.auth import session_roles

FIELDS = ("scenery_score", "photo_quality_score", "showcase_cover_url", "showcase_review_note")
FORM_ARGS: dict[str, dict[str, Any]] = {
    "scenery_score": {
        "label": "Красота, 0–5",
        "description": (
            "Оценка редактора: 0 — низкая, 5 — выдающаяся. Для маршрута оцените "
            "его места. Пусто — не проверено. Вес 60%."
        ),
        "validators": [Optional(), NumberRange(min=0, max=5)],
    },
    "photo_quality_score": {
        "label": "Качество обложки, 0–5",
        "description": (
            "Ручная оценка именно указанной обложки: композиция, свет, "
            "резкость. Вес 40%. Не оценка числа пикселей."
        ),
        "validators": [Optional(), NumberRange(min=0, max=5)],
    },
    "showcase_cover_url": {
        "label": "Проверенная обложка",
        "description": (
            "Точный URL/path текущей обложки каталога; после замены фото оценка "
            "перестаёт повышать карточку."
        ),
    },
    "showcase_review_note": {
        "label": "Основание оценки",
        "description": (
            "Кто и когда проверил места и фото, источники и причина оценки. "
            "Обязательно для проверенной пары оценок."
        ),
    },
}


def validate_assessment(data: dict[str, Any]) -> None:
    for key in FIELDS[:2]:
        value = data.get(key)
        if value is not None and (
            isinstance(value, bool) or not math.isfinite(float(value)) or not 0 <= float(value) <= 5
        ):
            raise ValueError(f"{key}: expected finite 0..5")
    if all(data.get(key) is not None for key in FIELDS[:2]) and (
        not str(data.get("showcase_cover_url") or "").strip()
        or not str(data.get("showcase_review_note") or "").strip()
    ):
        raise ValueError("Reviewed scores require cover URL and provenance note")


def guard_assessment(data: dict[str, Any], model: Any, request: Request) -> None:
    changed = any(key in data and data[key] != getattr(model, key, None) for key in FIELDS)
    if not changed:
        return
    if not {"admin", "editor"}.intersection(session_roles(request)):
        raise AppError(
            code="forbidden", message="Editorial assessment requires admin/editor", status_code=403
        )
    validate_assessment({key: data.get(key, getattr(model, key, None)) for key in FIELDS})
