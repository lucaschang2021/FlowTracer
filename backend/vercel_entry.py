"""Vercel Fluid Compute ASGI entrypoint for FlowTracer Free Beta Web SaaS.

Normalizes Vercel Marketplace Neon Postgres / Upstash Redis environment
variables before importing ``app.main``, runs a guarded one-time Alembic
migration on fresh databases when ``AUTO_MIGRATE=true``, installs a bounded
inline collection pipeline dispatcher on ``app.state.collection_dispatcher``,
and exposes CRON_SECRET-protected Vercel Schedule routes for scheduled
collection, daily digests, and on-demand real-model evaluation.
"""

from __future__ import annotations

import asyncio
import hmac
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

_MAX_INLINE_RAW_ITEMS = 20
_MAX_INLINE_ANALYSES_PER_ITEM = 10
_MIGRATION_LOCK_KEY = 728_194_021_337
_EXPECTED_HEAD_REVISION = "20261127_0012"
_FAKE_EVAL_REASON = "Deterministic local opportunity evaluation."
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
from fastapi import Query, Request, Response  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from sqlalchemy import desc, func, select, text, update  # noqa: E402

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
from app.models.entities import (  # noqa: E402
    BackendName,
    CollectionRun,
    CollectionRunStatus,
)
from app.models.opportunity import OpportunityItem, OpportunityScore  # noqa: E402
from app.services.acquisition import recover_stale_runs, schedule_due_sources  # noqa: E402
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
from app.services.webhook_dispatch import (  # noqa: E402
    dispatch_daily_digests,
    dispatch_recent_notification_alerts,
)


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


def _verify_cron_secret(request: Request) -> JSONResponse | None:
    expected = (os.environ.get("CRON_SECRET") or "").strip()
    if len(expected) < 16:
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "cron_not_configured",
                    "message": "Schedule secret is not configured",
                }
            },
        )
    auth = (request.headers.get("authorization") or "").strip()
    if not hmac.compare_digest(auth, f"Bearer {expected}"):
        return JSONResponse(
            status_code=401,
            content={
                "error": {
                    "code": "unauthorized",
                    "message": "Invalid schedule authorization token",
                }
            },
        )
    return None


async def _run_downstream_stages(
    factory: Any,
    publisher: Any,
    raw_item_ids: list[str],
    *,
    source_id: UUID | None = None,
) -> tuple[int, int]:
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

    evaluated = 0
    try:
        evaluated = await dispatch_pending_opportunities(
            factory,
            opportunity_provider,
            settings,
            batch_size=_MAX_INLINE_RAW_ITEMS,
            source_id=source_id,
        )
    except Exception as exc:
        get_logger().warning(
            "vercel_inline_opportunity_eval_failed",
            exception_type=type(exc).__name__,
        )

    alerts = 0
    try:
        alerts = await dispatch_recent_notification_alerts(factory)
    except Exception as exc:
        get_logger().warning(
            "vercel_inline_webhook_dispatch_failed",
            exception_type=type(exc).__name__,
        )
    return evaluated, alerts


async def _run_single_collection(
    factory: Any,
    publisher: Any,
    run_id: UUID,
    correlation_id: str,
) -> tuple[bool, int, int]:
    async with factory() as session:
        source_id = await session.scalar(
            select(CollectionRun.source_id).where(CollectionRun.id == run_id)
        )
    repository = SqlAlchemyAcquisitionRunRepository(factory)
    native = NativeAcquisitionBackend(SafeFetcher())
    raw_item_ids: list[str] = []
    ok = await execute_route_run(
        repository,
        run_id,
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
    evaluated, alerts = await _run_downstream_stages(
        factory, publisher, raw_item_ids, source_id=source_id
    )
    return ok, evaluated, alerts


async def _execute_inline_pipeline(run_id: str, correlation_id: str) -> None:
    settings = get_settings()

    async def _run_with_factory(factory: Any) -> None:
        async def _execute(publisher: Any) -> None:
            await _run_single_collection(factory, publisher, UUID(run_id), correlation_id)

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


async def _mark_fake_opportunities_for_rescore(factory: Any, *, limit: int) -> int:
    """Bump ``updated_at`` on top fake-scored active opportunities so real LLM scores v+1."""
    now = datetime.now(UTC)
    latest_ver = (
        select(
            OpportunityScore.opportunity_id.label("opp_id"),
            func.max(OpportunityScore.evaluation_version).label("max_ver"),
        )
        .group_by(OpportunityScore.opportunity_id)
        .subquery()
    )
    async with factory() as session:
        ids = list(
            (
                await session.scalars(
                    select(OpportunityItem.id)
                    .join(latest_ver, latest_ver.c.opp_id == OpportunityItem.id)
                    .join(
                        OpportunityScore,
                        (OpportunityScore.opportunity_id == latest_ver.c.opp_id)
                        & (OpportunityScore.evaluation_version == latest_ver.c.max_ver),
                    )
                    .where(
                        OpportunityItem.status == "active",
                        OpportunityScore.reason == _FAKE_EVAL_REASON,
                    )
                    .order_by(
                        desc(OpportunityScore.overall_score),
                        desc(OpportunityItem.created_at),
                    )
                    .limit(limit)
                )
            ).all()
        )
        if not ids:
            return 0
        await session.execute(
            update(OpportunityItem).where(OpportunityItem.id.in_(ids)).values(updated_at=now)
        )
        await session.commit()
        return len(ids)


@app.api_route(
    "/api/internal/schedules/collect",
    methods=["POST", "GET"],
    include_in_schema=False,
)
async def _vercel_scheduled_collect(
    request: Request,
    max_sources: int = Query(3, ge=1, le=6),
) -> Response:
    if (denied := _verify_cron_secret(request)) is not None:
        return denied
    settings = get_settings()

    async def _run(factory: Any) -> dict[str, Any]:
        scheduled = await schedule_due_sources(factory, batch_size=max_sources)
        await recover_stale_runs(factory, batch_size=max_sources)
        async with factory() as session:
            run_ids = list(
                (
                    await session.scalars(
                        select(CollectionRun.id)
                        .where(CollectionRun.status == CollectionRunStatus.QUEUED)
                        .order_by(CollectionRun.created_at.asc(), CollectionRun.id.asc())
                        .limit(max_sources)
                    )
                ).all()
            )
        runs_succeeded = 0
        evaluated_total = 0
        alerts_total = 0
        for run_id in run_ids:
            ok, evaluated, alerts = await _run_single_collection(
                factory, None, run_id, str(uuid4())
            )
            runs_succeeded += int(ok)
            evaluated_total += evaluated
            alerts_total += alerts
        if not run_ids:
            provider = build_opportunity_dependency(settings)
            evaluated_total = await dispatch_pending_opportunities(
                factory, provider, settings, batch_size=_MAX_INLINE_RAW_ITEMS
            )
            alerts_total = await dispatch_recent_notification_alerts(factory)
        return {
            "ok": True,
            "sources_scheduled": scheduled,
            "runs_executed": len(run_ids),
            "runs_succeeded": runs_succeeded,
            "evaluated": evaluated_total,
            "alerts_dispatched": alerts_total,
        }

    payload = await with_database(settings, _run)
    return JSONResponse(status_code=200, content=payload)


@app.api_route(
    "/api/internal/schedules/daily-digest",
    methods=["POST", "GET"],
    include_in_schema=False,
)
async def _vercel_scheduled_daily_digest(request: Request) -> Response:
    if (denied := _verify_cron_secret(request)) is not None:
        return denied
    settings = get_settings()

    async def _run(factory: Any) -> dict[str, Any]:
        summary = await dispatch_daily_digests(factory)
        return {
            "ok": True,
            "users_checked": summary.users_checked,
            "digests_sent": summary.digests_sent,
            "users_skipped": summary.users_skipped,
            "users_failed": summary.users_failed,
        }

    payload = await with_database(settings, _run)
    return JSONResponse(status_code=200, content=payload)


@app.api_route(
    "/api/internal/schedules/evaluate",
    methods=["POST", "GET"],
    include_in_schema=False,
)
async def _vercel_scheduled_evaluate(
    request: Request,
    limit: int = Query(10, ge=1, le=20),
    rescore_fake: bool = Query(False),
) -> Response:
    if (denied := _verify_cron_secret(request)) is not None:
        return denied
    settings = get_settings()
    if rescore_fake and settings.ai_provider == "fake":
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "fake_provider_active",
                    "message": "Switch AI_PROVIDER to openai_compatible before rescoring fake",
                }
            },
        )

    async def _run(factory: Any) -> dict[str, Any]:
        rescore_candidates = (
            await _mark_fake_opportunities_for_rescore(factory, limit=limit) if rescore_fake else 0
        )
        provider = build_opportunity_dependency(settings)
        evaluated = await dispatch_pending_opportunities(
            factory, provider, settings, batch_size=limit
        )
        alerts = await dispatch_recent_notification_alerts(factory)
        return {
            "ok": True,
            "ai_provider": settings.ai_provider,
            "ai_model": settings.ai_model,
            "rescore_candidates": rescore_candidates,
            "evaluated": evaluated,
            "alerts_dispatched": alerts,
        }

    payload = await with_database(settings, _run)
    return JSONResponse(status_code=200, content=payload)


app.state.collection_dispatcher = _dispatch_collection_inline
