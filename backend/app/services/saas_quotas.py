"""Free-Beta soft quota guardrails (all default to 0 = unlimited)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.models.entities import AIUsageRecord, Analysis, AnalysisStatus, Radar, Source

_ACTIVE_QUOTA_ANALYSIS_STATUSES: tuple[AnalysisStatus, ...] = (
    AnalysisStatus.RUNNING,
    AnalysisStatus.COMPLETED,
)


@dataclass(frozen=True, slots=True)
class QuotaLimits:
    """Optional per-user Free-Beta caps where 0 means unlimited."""

    max_radars: int = 0
    max_sources: int = 0
    daily_analyses: int = 0

    @classmethod
    def from_settings(cls, settings: Settings | None) -> QuotaLimits:
        if settings is None:
            return cls()
        return cls(
            max_radars=settings.free_beta_max_radars,
            max_sources=settings.free_beta_max_sources,
            daily_analyses=settings.free_beta_daily_analyses,
        )


def _advisory_lock_key(scope: str, user_id: UUID) -> int:
    digest = hashlib.blake2b(
        f"flowtracer:quota:{scope}:{user_id}".encode(),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


async def acquire_quota_lock(session: AsyncSession, *, scope: str, user_id: UUID) -> None:
    """Serialize concurrent per-user quota checks via PostgreSQL advisory lock."""
    bind = getattr(session, "bind", None)
    if bind is None:
        get_bind = getattr(session, "get_bind", None)
        if callable(get_bind):
            try:
                bind = get_bind()
            except Exception:
                bind = None
    dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
    if dialect_name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _advisory_lock_key(scope, user_id)},
        )


_acquire_quota_lock = acquire_quota_lock


async def count_active_radars(session: AsyncSession, *, user_id: UUID) -> int:
    total = await session.scalar(
        select(func.count())
        .select_from(Radar)
        .where(Radar.user_id == user_id, Radar.deleted_at.is_(None))
    )
    return int(total or 0)


async def count_active_sources(session: AsyncSession, *, user_id: UUID) -> int:
    total = await session.scalar(
        select(func.count())
        .select_from(Source)
        .where(Source.user_id == user_id, Source.deleted_at.is_(None))
    )
    return int(total or 0)


async def count_daily_analyses(
    session: AsyncSession,
    *,
    user_id: UUID,
    now: datetime | None = None,
) -> int:
    """Count distinct user analyses consuming today's UTC quota."""
    reference = (now or datetime.now(UTC)).astimezone(UTC)
    day_start = reference.replace(hour=0, minute=0, second=0, microsecond=0)
    used_llm_today = exists(
        select(AIUsageRecord.id).where(
            AIUsageRecord.user_id == user_id,
            AIUsageRecord.analysis_id == Analysis.id,
            AIUsageRecord.task_type == "analysis",
            AIUsageRecord.created_at >= day_start,
        )
    )
    in_flight_or_completed_today = Analysis.status.in_(_ACTIVE_QUOTA_ANALYSIS_STATUSES) & (
        func.coalesce(Analysis.updated_at, Analysis.created_at) >= day_start
    )
    total = await session.scalar(
        select(func.count(func.distinct(Analysis.id)))
        .select_from(Analysis)
        .join(Radar, Radar.id == Analysis.radar_id)
        .where(
            Radar.user_id == user_id,
            or_(in_flight_or_completed_today, used_llm_today),
        )
    )
    return int(total or 0)


def _quota_error(*, resource: str, limit: int, current: int, requested: int) -> AppError:
    return AppError(
        status_code=429,
        code="quota_exceeded",
        message=f"Free beta {resource} quota exceeded",
        details={
            "resource": resource,
            "limit": limit,
            "current": current,
            "requested": requested,
        },
    )


async def enforce_radar_quota(
    session: AsyncSession,
    *,
    user_id: UUID,
    settings: Settings | None,
    additional: int = 1,
) -> None:
    limit = QuotaLimits.from_settings(settings).max_radars
    if additional <= 0 or limit <= 0:
        return
    await acquire_quota_lock(session, scope="radars", user_id=user_id)
    current = await count_active_radars(session, user_id=user_id)
    if current + additional > limit:
        raise _quota_error(resource="radars", limit=limit, current=current, requested=additional)


async def enforce_source_quota(
    session: AsyncSession,
    *,
    user_id: UUID,
    settings: Settings | None,
    additional: int = 1,
) -> None:
    limit = QuotaLimits.from_settings(settings).max_sources
    if additional <= 0 or limit <= 0:
        return
    await acquire_quota_lock(session, scope="sources", user_id=user_id)
    current = await count_active_sources(session, user_id=user_id)
    if current + additional > limit:
        raise _quota_error(resource="sources", limit=limit, current=current, requested=additional)


async def enforce_daily_analysis_quota(
    session: AsyncSession,
    *,
    user_id: UUID,
    settings: Settings | None,
    additional: int = 1,
    now: datetime | None = None,
) -> None:
    limit = QuotaLimits.from_settings(settings).daily_analyses
    if additional <= 0 or limit <= 0:
        return
    await acquire_quota_lock(session, scope="daily_analyses", user_id=user_id)
    current = await count_daily_analyses(session, user_id=user_id, now=now)
    if current + additional > limit:
        raise _quota_error(
            resource="daily_analyses", limit=limit, current=current, requested=additional
        )
