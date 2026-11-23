"""Free-Beta soft quota guardrails (all default to 0 = unlimited)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.models.entities import Analysis, Radar, Source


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
    reference = (now or datetime.now(UTC)).astimezone(UTC)
    day_start = reference.replace(hour=0, minute=0, second=0, microsecond=0)
    total = await session.scalar(
        select(func.count())
        .select_from(Analysis)
        .join(Radar, Radar.id == Analysis.radar_id)
        .where(Radar.user_id == user_id, Analysis.created_at >= day_start)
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
    current = await count_daily_analyses(session, user_id=user_id, now=now)
    if current + additional > limit:
        raise _quota_error(
            resource="daily_analyses", limit=limit, current=current, requested=additional
        )
