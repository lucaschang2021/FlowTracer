"""Vercel Fluid Compute ASGI entrypoint for FlowTracer Free Beta Web SaaS.

Normalizes Vercel Marketplace Neon Postgres / Upstash Redis environment
variables before importing ``app.main``, runs a guarded one-time Alembic
migration on fresh databases when ``AUTO_MIGRATE=true``, and installs a bounded
inline collection pipeline dispatcher on ``app.state.collection_dispatcher`` so
manual collections, opportunity evaluations, and real webhook alerts work on
Vercel Hobby without a separate always-on Celery daemon.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from uuid import UUID

_MAX_INLINE_RAW_ITEMS = 20
_MAX_INLINE_ANALYSES_PER_ITEM = 10
_MIGRATION_LOCK_KEY = 728_194_021_337
_EXPECTED_HEAD_REVISION = "20261125_0011"
_MIGRATION_DONE = False
_MIGRATION_LOCK = asyncio.Lock()


def _normalize_vercel_env() -> None:
    raw_db = (
        os.environ.get("DATABASE_URL_UNPOOLED") or os.environ.get("DATABASE_URL") or ""
    ).strip()
    if raw_db.startswith("postgresql://"):
        os.environ["DATABASE_URL"] = "postgresql+asyncpg://" + raw_db[len("postgresql://") :]
    elif raw_db.startswith("postgres://"):
        os.environ["DATABASE_URL"] = "postgresql+asyncpg://" + raw_db[len("postgres://") :]

    redis_url = (os.environ.get("REDIS_URL") or "").strip()
    if redis_url:
        os.environ.setdefault("CELERY_BROKER_URL", redis_url)
        os.environ.setdefault("CELERY_RESULT_BACKEND", redis_url)

    defaults = {
        "FLOWTRACER_ENV": "production",
        "FLOWTRACER_LOG_LEVEL": "INFO",
        "FLOWTRACER_APP_VERSION": "0.1.0",
        "FLOWTRACER_API_HOST": "127.0.0.1",
        "FLOWTRACER_API_PORT": "8000",
        "AUTO_MIGRATE": "true",
        "ALLOW_LOCAL_LLM_HTTP": "false",
        "ACCESS_TOKEN_TTL_MINUTES": "15",
        "REFRESH_TOKEN_TTL_DAYS": "30",
        "JWT_ISSUER": "flowtracer-api",
        "JWT_AUDIENCE": "flowtracer-desktop",
        "AI_PROVIDER": "fake",
        "AI_MODEL": "flowtracer-fake-v1",
        "AI_RESPONSE_FORMAT": "json_object",
        "AI_INPUT_COST_PER_MILLION": "0",
        "AI_OUTPUT_COST_PER_MILLION": "0",
        "EMBEDDING_PROVIDER": "fake",
        "EMBEDDING_MODEL": "flowtracer-fake-embedding-v1",
        "EMBEDDING_INPUT_COST_PER_MILLION": "0",
        "EMBEDDING_CHUNK_SIZE": "1200",
        "EMBEDDING_CHUNK_OVERLAP": "200",
        "FREE_BETA_MAX_RADARS": "3",
        "FREE_BETA_MAX_SOURCES": "15",
        "FREE_BETA_DAILY_ANALYSES": "50",
    }
    for key, value in defaults.items():
        os.environ.setdefault(key, value)


_normalize_vercel_env()

from alembic.config import Config as AlembicConfig  # noqa: E402
from fastapi import Request, Response  # noqa: E402
from sqlalchemy import text  # noqa: E402

from alembic import command as alembic_command  # noqa: E402
from app.core.composition import (  # noqa: E402
    build_analysis_dependency,
    build_opportunity_dependency,
    with_database,
    with_events,
)
from app.core.config import get_settings  # noqa: E402
from app.core.context import bind_context, reset_context  # noqa: E402
from app.core.logging import get_logger  # noqa: E402
from app.main import app  # noqa: E402
from app.models.entities import BackendName  # noqa: E402
from app.services.acquisition_route import execute_route_run  # noqa: E402
from app.services.acquisition_run_repository import SqlAlchemyAcquisitionRunRepository  # noqa: E402
from app.services.cleaning import clean_raw_item  # noqa: E402
from app.services.intelligence import publish_analysis_completed, run_analysis  # noqa: E402
from app.services.native_acquisition import (  # noqa: E402
    NativeAcquisitionBackend,
    SafeCrawlTransport,
)
from app.services.notifications import dispatch_notifications  # noqa: E402
from app.services.opportunity_evaluation import dispatch_pending_opportunities  # noqa: E402
from app.services.safe_fetcher import SafeFetcher  # noqa: E402
from app.services.webhook_dispatch import dispatch_recent_notification_alerts  # noqa: E402


def _run_alembic_upgrade_sync() -> None:
    backend_dir = Path(__file__).resolve().parent
    cfg = AlembicConfig(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    alembic_command.upgrade(cfg, "head")


async def _is_at_head_revision() -> bool:
    factory = getattr(app.state, "session_factory", None)
    if factory is None:
        return False
    try:
        async with factory() as session:
            rev = await session.scalar(text("SELECT version_num FROM alembic_version LIMIT 1"))
            return str(rev or "") == _EXPECTED_HEAD_REVISION
    except Exception:
        return False


async def _ensure_database_migrated() -> None:
    global _MIGRATION_DONE
    if _MIGRATION_DONE or os.environ.get("AUTO_MIGRATE", "true").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        _MIGRATION_DONE = True
        return
    async with _MIGRATION_LOCK:
        if _MIGRATION_DONE:
            return
        if await _is_at_head_revision():
            _MIGRATION_DONE = True
            return
        factory = getattr(app.state, "session_factory", None)
        if factory is None:
            await asyncio.to_thread(_run_alembic_upgrade_sync)
            _MIGRATION_DONE = True
            return
        async with factory() as lock_session:
            await lock_session.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": _MIGRATION_LOCK_KEY},
            )
            try:
                if not await _is_at_head_revision():
                    await asyncio.to_thread(_run_alembic_upgrade_sync)
                _MIGRATION_DONE = True
            finally:
                await lock_session.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": _MIGRATION_LOCK_KEY},
                )


@app.middleware("http")
async def _vercel_auto_migrate_middleware(request: Request, call_next: Any) -> Response:
    if not _MIGRATION_DONE and request.url.path != "/api/v1/health/live":
        await _ensure_database_migrated()
    response: Response = await call_next(request)
    return response


async def _run_downstream_stages(
    factory: Any,
    publisher: Any,
    raw_item_ids: list[str],
) -> None:
    settings = get_settings()
    analysis_provider = build_analysis_dependency(settings)
    opportunity_provider = build_opportunity_dependency(settings)

    for raw_item_id in raw_item_ids[:_MAX_INLINE_RAW_ITEMS]:
        try:
            cleaned = await clean_raw_item(factory, UUID(raw_item_id))
            for analysis_id in cleaned.analysis_ids[:_MAX_INLINE_ANALYSES_PER_ITEM]:
                completed = await run_analysis(factory, analysis_id, analysis_provider, settings)
                if completed:
                    await publish_analysis_completed(factory, analysis_id, publisher)
                    await dispatch_notifications(factory, publisher, analysis_id=analysis_id)
        except Exception as exc:
            get_logger().warning(
                "vercel_inline_analysis_failed",
                raw_item_id=raw_item_id,
                exception_type=type(exc).__name__,
            )

    try:
        await dispatch_pending_opportunities(
            factory,
            opportunity_provider,
            settings,
            batch_size=_MAX_INLINE_RAW_ITEMS,
        )
    except Exception as exc:
        get_logger().warning(
            "vercel_inline_opportunity_eval_failed",
            exception_type=type(exc).__name__,
        )

    try:
        await dispatch_recent_notification_alerts(factory)
    except Exception as exc:
        get_logger().warning(
            "vercel_inline_webhook_dispatch_failed",
            exception_type=type(exc).__name__,
        )


async def _execute_inline_pipeline(run_id: str, correlation_id: str) -> None:
    settings = get_settings()
    raw_item_ids: list[str] = []

    async def _run_with_factory(factory: Any) -> None:
        repository = SqlAlchemyAcquisitionRunRepository(factory)
        native = NativeAcquisitionBackend(SafeFetcher())

        async def _execute(publisher: Any) -> None:
            await execute_route_run(
                repository,
                UUID(run_id),
                backends={
                    BackendName.RSS: native,
                    BackendName.NATIVE_HTTP: native,
                    BackendName.SCRAPLING_HTTP: NativeAcquisitionBackend(SafeFetcher()),
                },
                correlation_id=correlation_id,
                task_id=f"vercel-{correlation_id[:16]}",
                raw_dispatch=lambda rid, _cid: raw_item_ids.append(rid),
                publisher=publisher,
                discovery_transport=SafeCrawlTransport(SafeFetcher()),
            )
            await _run_downstream_stages(factory, publisher, raw_item_ids)

        try:
            await with_events(settings, _execute)
        except Exception:
            await _execute(None)

    await with_database(settings, _run_with_factory)


def _dispatch_collection_inline(run_id: str, correlation_id: str) -> None:
    tokens = bind_context(request_id=correlation_id, correlation_id=correlation_id)
    try:
        asyncio.run(_execute_inline_pipeline(run_id, correlation_id))
    finally:
        reset_context(tokens)


app.state.collection_dispatcher = _dispatch_collection_inline
