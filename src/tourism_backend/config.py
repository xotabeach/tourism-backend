from enum import StrEnum
from functools import lru_cache
from string import Formatter
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_LOCAL_PLACEHOLDER_MARKERS = (
    "local-tourism-password",
    "local-minio-password",
)
_JWT_PLACEHOLDER_MARKERS = (
    "replace-with",
    "change-me",
    "local-jwt-signing-key",
)
_ADMIN_SESSION_PLACEHOLDER_MARKERS = (
    "replace-with",
    "change-me",
    "local-admin-session",
)


class AppEnvironment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class AIProvider(StrEnum):
    MOCK = "mock"
    GEMINI = "gemini"
    OLLAMA = "ollama"
    LMSTUDIO = "lmstudio"
    DEEPSEEK = "deepseek"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    app_name: str = "tourism-backend"
    app_env: AppEnvironment = AppEnvironment.LOCAL
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000
    # Local DX defaults only. Non-local deployments must override via env
    # (see validate_settings / refuse placeholder credentials).
    database_url: str = "postgresql+asyncpg://tourism:local-tourism-password@localhost:5432/tourism"
    database_url_sync: str = (
        "postgresql+psycopg://tourism:local-tourism-password@localhost:5432/tourism"
    )
    redis_url: str = "redis://localhost:6379/0"

    jwt_signing_key: str = "local-jwt-signing-key-dev-only-not-for-prod"
    jwt_issuer: str = "crimeatrip-local"
    jwt_audience: str = "crimeatrip-mobile"
    jwt_access_ttl_minutes: int = Field(default=15, ge=1, le=1440)
    jwt_refresh_ttl_days: int = Field(default=30, ge=1, le=365)
    # None = auto (True for local only). Explicit True/False overrides.
    # Never allowed outside local/test — see validate_settings.
    auth_otp_accept_any: bool | None = None
    # Keeps the generated OTP readable for local/test troubleshooting.
    # None = auto (True for local/test). Refused in staging/production.
    auth_otp_store_debug_code: bool | None = None
    # Opt-in store-review access, restricted to non-routable synthetic numbers.
    review_account_enabled: bool = False
    review_account_phone: str | None = Field(default=None, pattern=r"^\+7000000[0-9]{4}$")
    review_account_code: SecretStr | None = None

    @field_validator("review_account_phone", "review_account_code", mode="before")
    @classmethod
    def _empty_review_setting(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("review_account_code")
    @classmethod
    def _review_code(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            code = value.get_secret_value()
            if len(code) != 4 or any(char not in "0123456789" for char in code):
                raise ValueError("Review code must contain four ASCII digits")
        return value

    @model_validator(mode="after")
    def _review_config(self) -> "Settings":
        if bool(self.review_account_phone) != bool(self.review_account_code):
            raise ValueError("Review phone and code must be configured together")
        if self.review_account_enabled and not self.review_account_phone:
            raise ValueError("Enabled review account requires phone and code")
        return self

    # OTP delivery. ``stub`` acknowledges jobs without a network call and is
    # deliberately the default for local/test and for a safe first deploy.
    sms_provider: Literal["stub", "smsaero"] = "stub"
    smsaero_email: str | None = None
    smsaero_api_key: SecretStr | None = None
    smsaero_base_url: str = "https://gate.smsaero.ru/v2"
    smsaero_timeout_seconds: float = Field(default=10, ge=3, le=60)
    sms_sender: str = Field(default="КРЫМТРИП", min_length=2, max_length=64)
    sms_otp_template: str = Field(default="Код подтверждения: {code}", min_length=2, max_length=640)
    sms_poll_interval_seconds: float = Field(default=20, ge=1, le=300)
    # Spec 17: how often to look for routes whose ground is not fetched yet.
    terrain_poll_interval_seconds: float = Field(default=60, ge=5, le=3600)
    sms_max_attempts: int = Field(default=3, ge=1, le=10)
    sms_daily_soft_budget: int = Field(default=500, ge=1)

    # Phase 6.5 ops admin (SQLAdmin). Session secret is separate from JWT.
    admin_enabled: bool = True
    admin_session_secret: str = "local-admin-session-secret-dev-only-not-for-prod"
    admin_bootstrap_login: str | None = None
    admin_bootstrap_password: str | None = None

    # Anonymous APK download counter. The salt only feeds a 30-minute dedupe
    # hash in Redis; set a real one in the environment outside local.
    apk_stats_enabled: bool = True
    apk_stats_salt: str = "local-apk-stats-salt-dev-only"

    # FCM HTTP v1 (optional). Leave empty → in-app only, no system push.
    fcm_service_account_json: str | None = None
    fcm_service_account_file: str | None = None

    # Phase 8B provider transport. Disabled until the deterministic builder
    # and domain validation pipeline are ready.
    ai_planning_enabled: bool = False
    ai_provider: AIProvider = AIProvider.MOCK
    ai_model: str | None = None
    ai_request_timeout_seconds: float = Field(default=60, ge=1, le=300)
    # Wall clock for *all* model calls in one chat turn, not per call. A turn
    # whose model asks for a tool spends two calls, so the per-call timeout
    # alone let a turn run for twice its budget while the mobile client had
    # long since given up. When the budget runs out mid-turn the reply from
    # the first call is sent as-is instead of failing the turn.
    ai_turn_budget_seconds: float = Field(default=40, ge=5, le=300)
    # A chat is a planning session, not a correspondence: past ~20 exchanges
    # it stops converging on a route and only grows the transcript (the model
    # itself never sees more than the last 12 turns anyway). On the limit the
    # session is closed and the app offers a fresh one.
    ai_chat_message_limit: int = Field(default=40, ge=6, le=400)
    # An untouched session is stale rather than ongoing; closing it lazily on
    # the next visit keeps "continue where I left off" honest for a few days
    # without a scheduled job.
    ai_chat_session_ttl_hours: int = Field(default=72, ge=1, le=24 * 30)
    ai_max_repair_attempts: int = Field(default=1, ge=0, le=2)
    ai_prompt_version: str = "v1"
    lm_studio_base_url: str | None = None
    lm_studio_model: str | None = None
    lm_studio_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    # Defaults to the current GA "latest" text model per ai.google.dev (checked
    # 2026-08-31 — re-verify before bumping, Google's model lineup moves fast).
    # Never hardcode this as the *only* option: gemini_fallback_models below is
    # what actually protects a chat turn when this one is rate-limited.
    gemini_model: str = "gemini-3.7-flash"
    # Older/cheaper models tried in order, left to right, whenever a model
    # earlier in the chain fails in a way another model could plausibly
    # survive (rate limit, 5xx, timeout — see gemini._RETRYABLE_STATUSES).
    # Keep this in sync with gemini_model when Google ships a newer GA model:
    # move the previous gemini_model to the front of this list instead of
    # dropping it. Every entry here was checked against the live API on
    # 2026-08-31 — gemini-2.5-flash used to sit at the end of this chain and
    # had to be removed: it still appears in the account's model list but
    # generateContent answers 404 "no longer available to new users", so it
    # was a dead rung. gemini-3.1-flash-lite anchors the chain because it is
    # the one model here that does no thinking at all (~26 tokens/turn).
    gemini_fallback_models: str = "gemini-3.6-flash,gemini-3.5-flash,gemini-3.1-flash-lite"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"

    # DeepSeek — второй облачный провайдер (документация проверена
    # 2026-09-04). API совместим с OpenAI: POST {base}/chat/completions,
    # ключ в заголовке Authorization: Bearer.
    deepseek_api_key: SecretStr | None = None
    # flash — дешёвая модель на каждый ход диалога; pro дороже втрое и для
    # подбора маршрута ничего не добавляет. Обе с контекстом 1M.
    deepseek_model: str = "deepseek-flash"
    # Резервная цепочка работает как у Gemini: при 429/5xx/таймауте ход
    # повторяется следующей моделью, а не падает пользователю в лицо.
    deepseek_fallback_models: str = "deepseek-v4-pro"
    deepseek_base_url: str = "https://api.deepseek.com"
    rag_enabled: bool = False
    rag_top_k: int = Field(default=4, ge=1, le=8)
    # "hash-v1" (default) keeps the deterministic bootstrap embedder; any
    # other value is treated as a sentence-transformers model name/path and
    # loaded locally in-process (requires the optional 'rag' extra).
    rag_embedding_model: str = "hash-v1"
    # Repeated questions ("что взять на пляж", "открыт ли Ай-Петри зимой") hit
    # the same knowledge_chunks rows — cache the retrieval, not the LLM
    # answer, since the answer is still personalized per session.
    rag_faq_cache_ttl_seconds: int = Field(default=86400, ge=60)
    # The index is brought in line with what is published once a night, at
    # this Moscow time, inside the API process (spec 18, D13). The pause
    # between embedded chunks leaves the CPU to the requests.
    rag_reindex_enabled: bool = True
    rag_reindex_hour: int = Field(default=3, ge=0, le=23)
    rag_reindex_minute: int = Field(default=30, ge=0, le=59)
    rag_reindex_pause_seconds: float = Field(default=0.3, ge=0, le=10)

    # Operator notifications for new support tickets; disabled by default.
    support_alert_channel: Literal["off", "telegram", "email", "both", "vk", "vk_email", "all"] = (
        "off"
    )
    support_alert_admin_origin: str = ""
    support_alert_bot_token: SecretStr | None = None
    support_alert_batch_seconds: int = Field(default=45, ge=0, le=300)
    support_alert_chat_id: str = ""
    support_alert_vk_token: SecretStr | None = None
    support_alert_vk_peer_ids: list[int] = Field(default_factory=list)
    support_alert_smtp_host: str = ""
    support_alert_smtp_port: int = Field(default=465, ge=1, le=65535)
    support_alert_smtp_user: str = ""
    support_alert_smtp_password: SecretStr | None = None
    support_alert_email_from: str = ""
    support_alert_email_to: str = ""

    # Separate help index, same MiniLM provider/weights as RAG. Opt-in only
    # after publication, indexing and a retrieval-quality check. Never use hash-v1.
    support_help_semantic_enabled: bool = False
    support_help_semantic_min_score: float = Field(default=0.55, ge=0.0, le=1.0)
    support_help_semantic_timeout_seconds: float = Field(default=1.5, ge=0.05, le=5.0)
    # How long a question may wait for the shared MiniLM slot before it gives
    # up and answers from lexical search. People who ask at the same moment
    # should get the same quality of answer, so they queue rather than being
    # handed the weaker result immediately.
    support_help_semantic_queue_seconds: float = Field(default=6.0, ge=0.0, le=30.0)
    # Queue depth past which waiting can no longer pay off. Guards the single
    # CPU slot against a pile-up; everyone over it still gets lexical search.
    support_help_semantic_max_waiting: int = Field(default=12, ge=1, le=200)

    # ADR-004/010 RoutingProvider. ``stub`` is synthetic local DX; ``2gis``
    # uses the server-side HTTP Routing API.  Keep the default conservative so
    # a missing external key can never silently change local/test behaviour.
    routing_provider: Literal["stub", "valhalla", "2gis"] = "stub"
    # Our own Valhalla in the private compose network (spec 12a).
    valhalla_base_url: str = "http://valhalla:8002"
    # OSM data build the graph and tiles come from (osmYYYYMMDD); written into
    # every routing snapshot so a monthly rebuild can be diffed (D25).
    osm_data_version: str | None = None
    # Static map images: our tileserver-gl on OSM tiles (spec 12a). 2GIS stays
    # only as an off-by-default fallback (D1).
    map_provider: Literal["osm", "2gis"] = "osm"
    tileserver_base_url: str = "http://tileserver:8080"
    # Goes into image URLs and cache keys; bump when style or tiles change (D22).
    map_source_version: str = Field(default="osm2", pattern=r"^[a-z0-9]{1,16}$")
    routing_timeout_seconds: float = Field(default=10, ge=1, le=60)
    # Keep the canonical name explicit, while accepting the two names used by
    # older deployment manifests during a rolling migration.  The value is
    # never serialized or exposed through the API.
    # Weather by route (BACKEND-40). The free Open-Meteo API is for
    # non-commercial use only; with a key the same API is served from the
    # customer domain under a paid plan.
    open_meteo_api_key: SecretStr | None = None
    weather_enabled: bool = True
    two_gis_http_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "TWO_GIS_HTTP_API_KEY",
            "TWO_GIS_ROUTING_API_KEY",
            "TWO_GIS_API_KEY",
        ),
    )
    two_gis_routing_base_url: str = "https://routing.api.2gis.com"
    two_gis_routing_alternative: int = Field(default=0, ge=0, le=3)
    # Demo keys currently expose a 50 km route cap. Production can raise this
    # only after the vendor subscription/terms are confirmed.
    two_gis_max_route_meters: int = Field(default=50_000, ge=100, le=1_000_000)
    # Comma-separated soft filters. The adapter records any returned road
    # types; the quality gate decides whether a route may be published.
    two_gis_routing_filters: str = "dirt_road,ferry"
    # Soft budget for a single log warning per day, not a hard cutoff — demo
    # quota is enforced by the vendor (429), this just flags unusual volume.
    two_gis_daily_call_budget: int = Field(default=500, ge=1)

    # Workstream A: stop-order optimization for AI-assembled routes. Separate
    # quota bucket from routing (2GIS TSP demo budget is 1000 tasks/month,
    # billed points x agents), so it gets its own provider switch and budget
    # rather than piggy-backing on routing_provider.
    tsp_provider: Literal["stub", "2gis"] = "stub"
    two_gis_tsp_daily_call_budget: int = Field(default=200, ge=1)

    # Workstream A: batched distance/duration lookups (candidate ranking,
    # "how far" hints). Own quota bucket and switch, same rationale as TSP.
    distance_matrix_provider: Literal["stub", "2gis"] = "stub"
    two_gis_distance_matrix_daily_call_budget: int = Field(default=300, ge=1)

    @property
    def otp_accept_any_enabled(self) -> bool:
        if self.auth_otp_accept_any is not None:
            return self.auth_otp_accept_any
        return self.app_env is AppEnvironment.LOCAL

    @property
    def otp_store_debug_code_enabled(self) -> bool:
        if self.auth_otp_store_debug_code is not None:
            return self.auth_otp_store_debug_code
        return self.app_env in {AppEnvironment.LOCAL, AppEnvironment.TEST}


def validate_settings(settings: Settings) -> None:
    """Refuse local-only auth shortcuts and placeholder credentials."""
    if settings.ai_planning_enabled and settings.ai_provider is AIProvider.LMSTUDIO:
        if not settings.lm_studio_base_url or not settings.lm_studio_model:
            raise RuntimeError(
                "LM_STUDIO_BASE_URL and LM_STUDIO_MODEL are required when "
                "AI_PROVIDER=lmstudio and AI_PLANNING_ENABLED=true"
            )
        if not settings.lm_studio_base_url.startswith(("http://", "https://")):
            raise RuntimeError("LM_STUDIO_BASE_URL must use http:// or https://")
    if settings.ai_planning_enabled and settings.ai_provider is AIProvider.GEMINI:
        key = settings.gemini_api_key
        if key is None or not key.get_secret_value().strip():
            raise RuntimeError(
                "GEMINI_API_KEY is required when AI_PROVIDER=gemini and AI_PLANNING_ENABLED=true"
            )

    if settings.ai_planning_enabled and settings.ai_provider is AIProvider.DEEPSEEK:
        key = settings.deepseek_api_key
        if key is None or not key.get_secret_value().strip():
            raise RuntimeError(
                "DEEPSEEK_API_KEY is required when AI_PROVIDER=deepseek and "
                "AI_PLANNING_ENABLED=true"
            )

    if settings.app_env in {AppEnvironment.STAGING, AppEnvironment.PRODUCTION}:
        if settings.otp_accept_any_enabled:
            msg = (
                "Refusing to start: AUTH_OTP_ACCEPT_ANY accepts any OTP code and "
                f"is not allowed when app_env={settings.app_env.value!r}"
            )
            raise RuntimeError(msg)
        if settings.otp_store_debug_code_enabled:
            msg = (
                "Refusing to start: AUTH_OTP_STORE_DEBUG_CODE stores OTP codes in "
                f"cleartext and is not allowed when app_env={settings.app_env.value!r}"
            )
            raise RuntimeError(msg)

    try:
        sms_fields = [
            (field_name, format_spec, conversion)
            for _literal, field_name, format_spec, conversion in Formatter().parse(
                settings.sms_otp_template
            )
            if field_name is not None
        ]
    except ValueError as exc:
        raise RuntimeError("SMS_OTP_TEMPLATE may only use the {code} placeholder") from exc
    if not sms_fields:
        raise RuntimeError("SMS_OTP_TEMPLATE must contain the {code} placeholder")
    if sms_fields != [("code", "", None)]:
        raise RuntimeError("SMS_OTP_TEMPLATE may only use the {code} placeholder")
    if settings.sms_provider == "smsaero":
        if not settings.smsaero_email or "@" not in settings.smsaero_email:
            raise RuntimeError("SMSAERO_EMAIL is required when SMS_PROVIDER=smsaero")
        key = settings.smsaero_api_key
        if key is None or not key.get_secret_value().strip():
            raise RuntimeError("SMSAERO_API_KEY is required when SMS_PROVIDER=smsaero")
        if not settings.smsaero_base_url.startswith("https://"):
            raise RuntimeError("SMSAERO_BASE_URL must use HTTPS")

    if settings.routing_provider == "2gis":
        key = settings.two_gis_http_api_key
        if key is None or not key.get_secret_value().strip():
            raise RuntimeError(
                "TWO_GIS_HTTP_API_KEY (or its legacy alias) is required when ROUTING_PROVIDER=2gis"
            )
        if not settings.two_gis_routing_base_url.startswith("https://"):
            raise RuntimeError("TWO_GIS_ROUTING_BASE_URL must use HTTPS")

    if settings.tsp_provider == "2gis":
        key = settings.two_gis_http_api_key
        if key is None or not key.get_secret_value().strip():
            raise RuntimeError(
                "TWO_GIS_HTTP_API_KEY (or its legacy alias) is required when TSP_PROVIDER=2gis"
            )

    if settings.distance_matrix_provider == "2gis":
        key = settings.two_gis_http_api_key
        if key is None or not key.get_secret_value().strip():
            raise RuntimeError(
                "TWO_GIS_HTTP_API_KEY (or its legacy alias) is required when "
                "DISTANCE_MATRIX_PROVIDER=2gis"
            )

    if settings.app_env in {AppEnvironment.LOCAL, AppEnvironment.TEST}:
        return
    blob = " ".join(
        (
            settings.database_url,
            settings.database_url_sync,
            settings.redis_url,
            settings.jwt_signing_key,
            settings.admin_session_secret,
        )
    )
    for marker in _LOCAL_PLACEHOLDER_MARKERS:
        if marker in blob:
            msg = (
                f"Refusing to start: placeholder credential {marker!r} is not "
                f"allowed when app_env={settings.app_env.value!r}"
            )
            raise RuntimeError(msg)
    for marker in _JWT_PLACEHOLDER_MARKERS:
        if marker in settings.jwt_signing_key.lower():
            msg = (
                "Refusing to start: placeholder JWT signing key is not "
                f"allowed when app_env={settings.app_env.value!r}"
            )
            raise RuntimeError(msg)
    if len(settings.jwt_signing_key) < 32:
        raise RuntimeError("JWT signing key must be at least 32 characters outside local/test")
    for marker in _ADMIN_SESSION_PLACEHOLDER_MARKERS:
        if marker in settings.admin_session_secret.lower():
            msg = (
                "Refusing to start: placeholder admin session secret is not "
                f"allowed when app_env={settings.app_env.value!r}"
            )
            raise RuntimeError(msg)
    if len(settings.admin_session_secret) < 32:
        raise RuntimeError("Admin session secret must be at least 32 characters outside local/test")
    if settings.admin_bootstrap_password and len(settings.admin_bootstrap_password) < 12:
        raise RuntimeError(
            "ADMIN_BOOTSTRAP_PASSWORD must be at least 12 characters outside local/test"
        )


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    validate_settings(settings)
    return settings
