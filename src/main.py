from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from dotenv import load_dotenv

# Load .env first so LOG_LEVEL can be set before logging.config
load_dotenv(override=False)

import logging

# Configure logging level from environment
log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level, logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from .api.graphql.http import AppGraphQLRouter
from .common.middleware.client_ip import ClientIPMiddleware
from .common.middleware.origin_guard import BrowserOriginGuardMiddleware
from .api.graphql.schema import schema as graphql_schema
from .api.rest.legacy import legacy_router
from .api.rest.v1 import api_router
from .common.config import (
    get_settings,
    nacos_config_change_callback,
    reload_settings,
)
from .common.crypto import fingerprint as pii_dek_fingerprint
from .common.database import get_db_session, get_session_maker, reload_engine
from .common.middleware.logging import LoggingMiddleware
from .apps.user.service import get_audit_log_failures
from .apps.admin.deps import require_admin
from .common.redis import close_redis


_MIN_SECRET_LENGTH = 32


def validate_startup_security(settings) -> None:
    """Enforce startup security gates and emit loud warnings for dev overrides.

    Hard gate (fail-fast):
    - When ``ALIYUN_CAPTCHA_ENABLED=true`` (the default), the Aliyun Captcha
      credentials and scene ID must all be present so a misconfigured instance
      never boots only to fail every verification code request with 503.

    Loud warnings (non-blocking so dev/test environments can still start):
    - ``ALIYUN_CAPTCHA_ENABLED=false`` or ``ALIYUN_CAPTCHA_FAIL_MODE!=closed``
    - Missing/short ``JWT_SECRET_KEY`` (HS256 without key file) or ``ADMIN_SECRET``
    - Empty ``ADMIN_ALLOWED_IPS`` or wildcard ``CORS_ALLOWED_ORIGINS``
    """
    if settings.aliyun_captcha_enabled:
        missing = [
            env_name
            for env_name, val in (
                ("ALIYUN_CAPTCHA_ACCESS_KEY_ID", settings.aliyun_captcha_access_key_id),
                (
                    "ALIYUN_CAPTCHA_ACCESS_KEY_SECRET",
                    settings.aliyun_captcha_access_key_secret,
                ),
                (
                    "ALIYUN_CAPTCHA_SCENE_ID_SEND_CODE",
                    settings.aliyun_captcha_scene_id_send_code,
                ),
            )
            if not (val and str(val).strip())
        ]
        if missing:
            raise RuntimeError(
                "Startup security gate failed: ALIYUN_CAPTCHA_ENABLED=true "
                f"but required settings are missing: {', '.join(missing)}. "
                "Configure Aliyun Captcha credentials or explicitly set "
                "ALIYUN_CAPTCHA_ENABLED=false in non-production environments."
            )
        if settings.aliyun_captcha_fail_mode != "closed":
            logger.warning(
                "SECURITY WARNING: ALIYUN_CAPTCHA_FAIL_MODE=%r (expected 'closed')",
                settings.aliyun_captcha_fail_mode,
            )
    else:
        logger.warning(
            "SECURITY WARNING: ALIYUN_CAPTCHA_ENABLED=false — "
            "verification-code sending has no CAPTCHA gate (non-production only)"
        )

    if (
        settings.jwt_algorithm.upper().startswith("HS")
        and not settings.jwt_secret_key_file
        and len(settings.jwt_secret_key or "") < _MIN_SECRET_LENGTH
    ):
        logger.warning(
            "SECURITY WARNING: JWT_SECRET_KEY is missing or shorter than %d chars",
            _MIN_SECRET_LENGTH,
        )

    if len(settings.admin_secret or "") < _MIN_SECRET_LENGTH:
        logger.warning(
            "SECURITY WARNING: ADMIN_SECRET is unset or shorter than %d chars",
            _MIN_SECRET_LENGTH,
        )

    if not settings.admin_allowed_ips:
        logger.warning(
            "SECURITY WARNING: ADMIN_ALLOWED_IPS is empty — admin API accepts any IP"
        )

    if "*" in (settings.cors_allowed_origins or []):
        logger.warning(
            "SECURITY WARNING: CORS_ALLOWED_ORIGINS contains wildcard '*'"
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""
    # Fail fast if the PII DEK is missing — encrypted columns cannot be read
    # without it, so a missing DEK must never degrade into a running service.
    logger.info("PII DEK loaded: fp=%s", pii_dek_fingerprint())

    # Verify DB connectivity — fail fast rather than silently running with no schema
    try:
        async with get_session_maker()() as session:
            await session.execute(text("SELECT 1"))
        logger.info("Database connection verified. Schema managed by Alembic.")
    except Exception as exc:
        raise RuntimeError(f"Database connection failed at startup: {exc}") from exc

    # Start Nacos config watcher for hot reload
    settings = get_settings()
    validate_startup_security(settings)
    if settings.nacos_enabled:
        from .common.nacos import (
            register_service_to_nacos,
            start_nacos_watcher,
        )

        start_nacos_watcher(on_change=nacos_config_change_callback)
        logger.info("Nacos config watcher started")

        # Register service to Nacos naming service
        svc = await register_service_to_nacos(
            server_addrs=settings.nacos_server_addrs,
            namespace=settings.nacos_namespace,
            service_name=settings.nacos_service_name,
            ip=settings.nacos_service_ip,
            port=settings.nacos_service_port,
            group=settings.nacos_group,
            cluster_name=settings.nacos_service_cluster,
            weight=settings.nacos_service_weight,
            username=settings.nacos_access_key,
            password=settings.nacos_secret_key,
        )
        logger.info(
            "Service registered to Nacos: %s @ %s:%s (cluster=%s, weight=%s)",
            settings.nacos_service_name,
            settings.nacos_service_ip,
            settings.nacos_service_port,
            settings.nacos_service_cluster,
            settings.nacos_service_weight,
        )
        # Store in app state for access in endpoints
        app.state.nacos_service_register = svc
    else:
        logger.info("Nacos config watcher disabled (NACOS_ENABLED=false)")

    yield

    # Shutdown
    settings = get_settings()
    if settings.nacos_enabled:
        from .common.nacos import stop_nacos_watcher

        await stop_nacos_watcher()
        logger.info("Nacos watcher stopped")
    await close_redis()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="THVote FastAPI Backend",
        version="0.2.1",
        lifespan=lifespan,
        # P-1: 生产不暴露 OpenAPI schema / Swagger / ReDoc（EXPOSE_API_DOCS=false）。
        docs_url="/docs" if settings.expose_api_docs else None,
        redoc_url="/redoc" if settings.expose_api_docs else None,
        openapi_url="/openapi.json" if settings.expose_api_docs else None,
    )

    # Logging middleware
    app.add_middleware(LoggingMiddleware)

    # Client IP → ContextVar(B-060 高级搜索 per-IP 限频等深层消费方用)
    app.add_middleware(ClientIPMiddleware)

    # Browser-origin guard: block lazy scripts on mutating endpoints (B-048).
    # No-op unless REQUIRE_BROWSER_ORIGIN is enabled.
    app.add_middleware(BrowserOriginGuardMiddleware)

    # CORS middleware: never combine wildcard "*" origins with credentials=True (M-6).
    settings = get_settings()
    allow_credentials = "*" not in (settings.cors_allowed_origins or [])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # GZip: vote-objects 等 JSON 响应体积大且可压(实测角色 100KB→23KB、
    # 曲目 255KB→32KB)。放在最外层;nginx 侧若已 gzip 不会二次压缩。
    # starlette 默认排除 text/event-stream 与二进制类型。
    # compresslevel=6:JSON 场景下压缩率与 9 几乎一致,但 CPU 更低;
    # <128KB 的响应在主线程压缩,避免拖慢 event loop。
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    # Health check endpoint
    @app.get("/health", tags=["system"])
    async def health(db: AsyncSession = Depends(get_db_session)) -> dict:
        try:
            await db.execute(text("SELECT 1"))
            db_status = "ok"
        except Exception as e:
            logger.warning("Health check DB query failed: %s", e)
            db_status = "unavailable"

        failures = get_audit_log_failures()
        result: dict = {
            "status": "degraded" if failures > 0 else "ok",
            "db_status": db_status,
            "vote_year": settings.vote_year,
        }
        if failures > 0:
            result["audit_failures"] = failures
        return result

    # Reload settings endpoint (for hot reload testing)
    # B-042:回显 DB host/port,必须鉴权(fail-closed secret + IP 白名单)
    @app.post(
        "/admin/reload-config",
        tags=["admin"],
        dependencies=[Depends(require_admin)],
    )
    async def reload_config() -> dict:
        """
        重新加载配置。

        从 Nacos 获取最新配置并更新环境变量。
        同时重新创建数据库连接池。
        """
        new_settings = reload_settings()
        await reload_engine()
        return {
            "status": "ok",
            "message": "Configuration and database engine reloaded",
            "database_url": new_settings.database.db_host
            + ":"
            + str(new_settings.database.db_port),
            "database_name": new_settings.database.db_name,
            "vote_year": new_settings.vote_year,
        }

    # Service discovery endpoint
    # B-042:暴露 Nacos 实例拓扑,必须鉴权
    @app.get(
        "/admin/discover/{service_name}",
        tags=["admin"],
        dependencies=[Depends(require_admin)],
    )
    async def discover_service(
        service_name: str,
        group: str | None = None,
        healthy_only: bool = False,
    ) -> dict:
        """
        从 Nacos 发现指定服务的实例列表。

        Args:
            service_name: Nacos 服务名
            group: 分组名，默认为配置的 NACOS_GROUP
            healthy_only: 是否只返回健康实例
        """
        settings = get_settings()
        group = group or settings.nacos_group

        from .common.nacos import discover_service_from_nacos

        instances = await discover_service_from_nacos(
            service_name=service_name,
            group=group,
            healthy_only=healthy_only,
            namespace=settings.nacos_namespace,
            server_addrs=settings.nacos_server_addrs,
            username=settings.nacos_access_key,
            password=settings.nacos_secret_key,
        )

        return {
            "service_name": service_name,
            "group": group,
            "healthy_only": healthy_only,
            "count": len(instances),
            "instances": [
                {
                    "ip": inst.ip,
                    "port": inst.port,
                    "healthy": inst.healthy,
                    "weight": inst.weight,
                    "cluster": inst.cluster_name,
                    "enabled": inst.enabled,
                    "metadata": inst.metadata,
                    "instance_id": inst.instance_id,
                }
                for inst in instances
            ],
        }

    # Self service discovery endpoint (discover this service)
    # B-042:暴露自身实例信息,必须鉴权
    @app.get(
        "/admin/discover-self",
        tags=["admin"],
        dependencies=[Depends(require_admin)],
    )
    async def discover_self(healthy_only: bool = False) -> dict:
        """
        发现当前服务的所有实例。

        基于 NACOS_SERVICE_NAME 配置的服务名进行查询。
        """
        settings = get_settings()
        from .common.nacos import get_service_register

        reg = get_service_register()
        if reg is None:
            return {
                "service_name": settings.nacos_service_name,
                "count": 0,
                "instances": [],
                "note": "Service not registered to Nacos (NACOS_ENABLED may be false)",
            }

        instances = await reg.discover(
            service_name=settings.nacos_service_name,
            group=settings.nacos_group,
            healthy_only=healthy_only,
        )

        return {
            "service_name": settings.nacos_service_name,
            "group": settings.nacos_group,
            "healthy_only": healthy_only,
            "count": len(instances),
            "instances": [
                {
                    "ip": inst.ip,
                    "port": inst.port,
                    "healthy": inst.healthy,
                    "weight": inst.weight,
                    "cluster": inst.cluster_name,
                    "enabled": inst.enabled,
                    "metadata": inst.metadata,
                    "instance_id": inst.instance_id,
                }
                for inst in instances
            ],
        }

    # REST API v1 endpoints
    app.include_router(api_router)

    # Legacy flat routes (old Rust gateway contract, served at root path).
    # See src/api/rest/legacy/ for the removal condition.
    app.include_router(legacy_router)

    # GraphQL endpoint (Strawberry).  AppGraphQLRouter guarantees every error
    # carries an `extensions` block (see api/graphql/http.py).
    # P-1: EXPOSE_API_DOCS=false 时同时关掉 GraphiQL IDE，只保留 POST /graphql。
    graphql_app = AppGraphQLRouter(
        graphql_schema,
        graphql_ide="graphiql" if settings.expose_api_docs else None,
    )
    app.include_router(graphql_app, prefix="/graphql")

    # Admin UI static files (optional — only if directory exists).
    # /admin-ui = Vue app (Vite build output, committed to src/admin_ui).
    # The legacy single-file /admin-ui-legacy panel has been retired (H-3).
    import os as _os
    from fastapi.staticfiles import StaticFiles
    _here = _os.path.dirname(__file__)
    _admin_ui_dir = _os.path.join(_here, "admin_ui")
    if _os.path.isdir(_admin_ui_dir):
        app.mount(
            "/admin-ui",
            StaticFiles(directory=_admin_ui_dir, html=True),
            name="admin_ui",
        )

    return app


app = create_app()
