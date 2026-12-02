import asyncio
import logging
import mimetypes
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from tourism_backend.api.errors import register_exception_handlers
from tourism_backend.api.observability import SlowRequestLogMiddleware, watch_event_loop_lag
from tourism_backend.api.router import api_router
from tourism_backend.config import AppEnvironment, Settings, get_settings
from tourism_backend.db.redis import create_redis_client
from tourism_backend.db.session import create_engine, create_session_factory
from tourism_backend.logging_config import configure_logging
from tourism_backend.modules.admin.application.bootstrap import ensure_bootstrap_admin
from tourism_backend.modules.admin.presentation.setup import mount_admin

# Prefer explicit MEDIA_ROOT (container: /app/data/media). Fallback walks from
# source layout `src/tourism_backend/main.py` → repo root / data / media.
_MEDIA_DIR = Path(
    os.environ.get(
        "MEDIA_ROOT",
        str(Path(__file__).resolve().parents[2] / "data" / "media"),
    )
)


class PublicMediaFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        # StaticFiles normalizes duplicate slashes and dot segments before this hook.
        if Path(path).parts[:1] == ("support",):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    from sqlalchemy.exc import SQLAlchemyError

    settings: Settings = app.state.settings
    try:
        await ensure_bootstrap_admin(app.state.session_factory, settings)
    except SQLAlchemyError:
        # Unit tests may construct the app without a live database.
        if settings.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}:
            raise
    await _warm_help_encoder(settings)
    from tourism_backend.modules.identity.application.sms_delivery import (
        poll_delivery_jobs,
        stop_delivery_poller,
        stop_immediate_deliveries,
    )

    sms_poller = asyncio.create_task(
        poll_delivery_jobs(app.state.session_factory, app.state.redis, settings),
        name="sms-delivery-poller",
    )
    from tourism_backend.modules.routes.application.terrain_job import (
        poll_route_terrain,
        stop_terrain_poller,
    )

    terrain_poller = asyncio.create_task(
        poll_route_terrain(app.state.session_factory, settings), name="route-terrain-poller"
    )
    from tourism_backend.modules.knowledge.application.reindex_job import (
        poll_knowledge_reindex,
        stop_knowledge_reindex,
    )

    knowledge_reindex = asyncio.create_task(
        poll_knowledge_reindex(app.state.session_factory, settings), name="knowledge-reindex"
    )
    support_alerts = None
    if settings.support_alert_channel != "off":
        from tourism_backend.modules.support.application.alerts import poll_alerts

        support_alerts = asyncio.create_task(
            poll_alerts(app.state.session_factory, settings), name="support-alert-poller"
        )
    loop_watch = asyncio.create_task(watch_event_loop_lag(), name="event-loop-lag")
    try:
        yield
    finally:
        loop_watch.cancel()
        if support_alerts is not None:
            support_alerts.cancel()
            with suppress(asyncio.CancelledError):
                await support_alerts
        await stop_knowledge_reindex(knowledge_reindex)
        await stop_terrain_poller(terrain_poller)
        await stop_delivery_poller(sms_poller)
        await stop_immediate_deliveries()
        await app.state.redis.aclose()
        await app.state.engine.dispose()


async def _warm_help_encoder(settings: Settings) -> None:
    """Loads MiniLM before the first support question, not during it.

    Loading is seconds-scale, and it happens inside the first `embed()`. Left
    to itself, the first question after every restart — and every question
    asked while the load runs — spends its whole budget waiting for weights
    and falls back to lexical search.

    Best-effort: a failure here only means the first question loads the model
    itself, exactly as it did before.
    """
    if not settings.support_help_semantic_enabled:
        return
    from tourism_backend.modules.support.application.help_semantic import help_query_encoder

    encoder = help_query_encoder(
        settings.rag_embedding_model,
        settings.support_help_semantic_timeout_seconds,
        settings.support_help_semantic_queue_seconds,
        settings.support_help_semantic_max_waiting,
    )
    if encoder is None:
        return
    try:
        await encoder.warm()
    except Exception:  # noqa: BLE001 — warmup must never keep the app from starting
        logging.getLogger(__name__).warning("support_help_warmup_failed", exc_info=True)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    if settings is not None:
        from tourism_backend.config import validate_settings

        validate_settings(resolved_settings)
    from tourism_backend.modules.support.application.alerts import validate_alert_settings

    validate_alert_settings(resolved_settings)
    configure_logging(resolved_settings)

    engine = create_engine(resolved_settings)
    session_factory = create_session_factory(engine)
    redis_client = create_redis_client(resolved_settings)

    app = FastAPI(
        title=resolved_settings.app_name,
        version="0.1.0",
        lifespan=_lifespan,
    )
    app.state.settings = resolved_settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.redis = redis_client
    register_exception_handlers(app)
    app.include_router(api_router)
    _MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    # The version policy reads the published APK manifest from here.
    app.state.media_dir = _MEDIA_DIR
    # The slim image carries no /etc/mime.types, so Python guesses nothing for
    # .apk and StaticFiles falls back to text/plain — a browser then renders
    # the installer as mojibake instead of downloading it. The build published
    # under /media/app is served from here.
    mimetypes.add_type("application/vnd.android.package-archive", ".apk")
    app.mount("/media", PublicMediaFiles(directory=str(_MEDIA_DIR)), name="media")
    mount_admin(app, session_factory=session_factory, settings=resolved_settings)
    # Caddy terminates TLS; without this SQLAdmin emits http:// links (mixed
    # content → unstyled UI) and login POSTs break CSRF after http→https redirect.
    from tourism_backend.modules.app_stats.application.apk_downloads import (
        ApkDownloadCounterMiddleware,
    )

    # Added before ProxyHeadersMiddleware so it sits inside it and sees the
    # real client address.
    app.add_middleware(ApkDownloadCounterMiddleware, media_dir=_MEDIA_DIR)
    app.add_middleware(SlowRequestLogMiddleware)
    if resolved_settings.app_env is not AppEnvironment.LOCAL:
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "tourism_backend.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.app_env is AppEnvironment.LOCAL,
    )


if __name__ == "__main__":
    main()
