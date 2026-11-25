"""Per-notification webhook alert delivery ledger, atomic claims, and fair scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import entities as ent
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig, WebhookAlertDelivery

DEFAULT_BASE_BACKOFF_SECONDS = 30
DEFAULT_MAX_BACKOFF_SECONDS = 1800
DEFAULT_STALE_CLAIM_SECONDS = 300

DELIVERY_CLAIMED = "claimed"
DELIVERY_DELIVERED = "delivered"
DELIVERY_SKIPPED = "skipped"
DELIVERY_FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DueAlertRow:
    """One due unread notification selected in fair round-robin order."""

    notification_id: UUID
    user_id: UUID
    created_at: datetime
    config: UserWebhookConfig


def _log() -> Any:
    return structlog.get_logger("app.services.webhook_delivery_store")


def _dialect_name(session: AsyncSession) -> str:
    bind = getattr(session, "bind", None)
    if bind is None:
        get_bind = getattr(session, "get_bind", None)
        if callable(get_bind):
            try:
                bind = get_bind()
            except Exception:
                bind = None
    name = getattr(getattr(bind, "dialect", None), "name", None)
    return str(name).lower() if name else "postgresql"


def compute_backoff_seconds(
    failure_count: int,
    *,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> int:
    """Compute bounded exponential backoff delay in seconds for ``failure_count >= 1``."""
    base = max(1, base_backoff_seconds)
    cap = max(base, max_backoff_seconds)
    exponent = min(max(failure_count, 1) - 1, 10)
    return min(cap, base * (1 << exponent))


async def select_due_alert_rows(
    session: AsyncSession,
    *,
    now_utc: datetime,
    cutoff: datetime,
    batch_size: int,
    stale_claim_seconds: int = DEFAULT_STALE_CLAIM_SECONDS,
) -> list[DueAlertRow]:
    """Select due unread notifications using per-user round-robin window ranking."""
    stale_before = now_utc - timedelta(seconds=max(1, stale_claim_seconds))
    n_cls, u_cls, d_cls = ent.Notification, UserWebhookConfig, WebhookAlertDelivery
    due_pred = or_(
        and_(
            d_cls.notification_id.is_(None),
            n_cls.created_at >= func.coalesce(u_cls.alert_window_started_at, cutoff),
        ),
        and_(
            d_cls.status == DELIVERY_FAILED,
            or_(d_cls.next_attempt_at.is_(None), d_cls.next_attempt_at <= now_utc),
        ),
        and_(
            d_cls.status == DELIVERY_CLAIMED,
            d_cls.claimed_at <= stale_before,
        ),
    )
    ranked = (
        select(
            n_cls.id.label("nid"),
            n_cls.user_id.label("uid"),
            n_cls.created_at.label("created_at"),
            func.row_number()
            .over(
                partition_by=n_cls.user_id,
                order_by=(n_cls.created_at.asc(), n_cls.id.asc()),
            )
            .label("user_rank"),
        )
        .join(u_cls, u_cls.user_id == n_cls.user_id)
        .outerjoin(d_cls, d_cls.notification_id == n_cls.id)
        .where(
            u_cls.enabled.is_(True),
            or_(u_cls.alert_backoff_until.is_(None), u_cls.alert_backoff_until <= now_utc),
            n_cls.status == ent.NotificationStatus.UNREAD,
            due_pred,
        )
        .subquery()
    )
    stmt = (
        select(ranked.c.nid, ranked.c.uid, ranked.c.created_at, u_cls)
        .join(u_cls, u_cls.user_id == ranked.c.uid)
        .order_by(ranked.c.user_rank.asc(), ranked.c.created_at.asc(), ranked.c.nid.asc())
        .limit(max(1, batch_size))
    )
    rows = (await session.execute(stmt)).all()
    return [DueAlertRow(row[0], row[1], row[2], row[3]) for row in rows]


async def claim_alert_delivery(
    factory: async_sessionmaker[AsyncSession],
    *,
    notification_id: UUID,
    user_id: UUID,
    now_utc: datetime,
    stale_claim_seconds: int = DEFAULT_STALE_CLAIM_SECONDS,
) -> bool:
    """Atomically insert or reclaim a delivery row before performing external HTTP I/O."""
    stale_before = now_utc - timedelta(seconds=max(1, stale_claim_seconds))
    d_cls = WebhookAlertDelivery
    try:
        async with factory() as session:
            insert_fn: Any = sqlite_insert if _dialect_name(session) == "sqlite" else pg_insert
            ins = (
                insert_fn(d_cls)
                .values(
                    notification_id=notification_id,
                    user_id=user_id,
                    status=DELIVERY_CLAIMED,
                    attempts=1,
                    claimed_at=now_utc,
                    next_attempt_at=None,
                    delivered_at=None,
                    last_error_code=None,
                )
                .on_conflict_do_nothing(index_elements=[d_cls.notification_id])
                .returning(d_cls.notification_id)
            )
            if (await session.execute(ins)).scalar_one_or_none() is not None:
                await session.commit()
                return True

            reclaim = (
                update(d_cls)
                .where(
                    d_cls.notification_id == notification_id,
                    or_(
                        and_(
                            d_cls.status == DELIVERY_FAILED,
                            or_(d_cls.next_attempt_at.is_(None), d_cls.next_attempt_at <= now_utc),
                        ),
                        and_(d_cls.status == DELIVERY_CLAIMED, d_cls.claimed_at <= stale_before),
                    ),
                )
                .values(
                    status=DELIVERY_CLAIMED,
                    attempts=d_cls.attempts + 1,
                    claimed_at=now_utc,
                    next_attempt_at=None,
                    updated_at=now_utc,
                )
                .returning(d_cls.notification_id)
            )
            reclaimed = (await session.execute(reclaim)).scalar_one_or_none()
            await session.commit()
            return reclaimed is not None
    except Exception:
        _log().warning(
            "webhook_alert_claim_failed",
            user_id=str(user_id),
            notification_id=str(notification_id),
        )
        return False


async def mark_delivery_succeeded(
    factory: async_sessionmaker[AsyncSession],
    *,
    notification_id: UUID,
    user_id: UUID,
    now_utc: datetime,
    anchor_at: datetime | None = None,
) -> bool:
    """Persist delivered status and reset per-user alert failure backoff."""
    d_cls, u_cls = WebhookAlertDelivery, UserWebhookConfig
    cfg_vals: dict[str, Any] = {
        "last_sent_at": now_utc,
        "last_error_code": None,
        "consecutive_alert_failures": 0,
        "alert_backoff_until": None,
    }
    if anchor_at is not None:
        cfg_vals["alert_window_started_at"] = func.coalesce(
            u_cls.alert_window_started_at, anchor_at
        )
    try:
        async with factory() as session:
            await session.execute(
                update(d_cls)
                .where(d_cls.notification_id == notification_id)
                .values(
                    status=DELIVERY_DELIVERED,
                    delivered_at=now_utc,
                    next_attempt_at=None,
                    last_error_code=None,
                    updated_at=now_utc,
                )
            )
            await session.execute(update(u_cls).where(u_cls.user_id == user_id).values(**cfg_vals))
            await session.commit()
            return True
    except Exception:
        _log().warning(
            "webhook_delivery_finalize_failed",
            user_id=str(user_id),
            notification_id=str(notification_id),
            target_status=DELIVERY_DELIVERED,
        )
        return False


async def mark_delivery_skipped(
    factory: async_sessionmaker[AsyncSession],
    *,
    notification_id: UUID,
    user_id: UUID,
    now_utc: datetime,
    anchor_at: datetime | None = None,
) -> bool:
    """Persist skipped status without modifying ``last_sent_at`` or ``last_error_code``."""
    d_cls, u_cls = WebhookAlertDelivery, UserWebhookConfig
    try:
        async with factory() as session:
            await session.execute(
                update(d_cls)
                .where(d_cls.notification_id == notification_id)
                .values(
                    status=DELIVERY_SKIPPED,
                    next_attempt_at=None,
                    last_error_code=None,
                    updated_at=now_utc,
                )
            )
            if anchor_at is not None:
                await session.execute(
                    update(u_cls)
                    .where(u_cls.user_id == user_id)
                    .values(
                        alert_window_started_at=func.coalesce(
                            u_cls.alert_window_started_at, anchor_at
                        )
                    )
                )
            await session.commit()
            return True
    except Exception:
        _log().warning(
            "webhook_delivery_finalize_failed",
            user_id=str(user_id),
            notification_id=str(notification_id),
            target_status=DELIVERY_SKIPPED,
        )
        return False


async def mark_delivery_failed(
    factory: async_sessionmaker[AsyncSession],
    *,
    notification_id: UUID,
    user_id: UUID,
    error_code: str,
    now_utc: datetime,
    anchor_at: datetime | None = None,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> tuple[int, datetime] | None:
    """Persist failed delivery status with bounded exponential per-user backoff."""
    d_cls, u_cls = WebhookAlertDelivery, UserWebhookConfig
    try:
        async with factory() as session:
            sel = select(u_cls.consecutive_alert_failures).where(u_cls.user_id == user_id)
            if _dialect_name(session) != "sqlite":
                sel = sel.with_for_update()
            current = int((await session.scalar(sel)) or 0)
            new_failures = current + 1
            delay = compute_backoff_seconds(
                new_failures,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            retry_at = now_utc + timedelta(seconds=delay)
            cfg_vals: dict[str, Any] = {
                "last_error_code": error_code,
                "consecutive_alert_failures": new_failures,
                "alert_backoff_until": retry_at,
            }
            if anchor_at is not None:
                cfg_vals["alert_window_started_at"] = func.coalesce(
                    u_cls.alert_window_started_at, anchor_at
                )
            await session.execute(
                update(d_cls)
                .where(d_cls.notification_id == notification_id)
                .values(
                    status=DELIVERY_FAILED,
                    next_attempt_at=retry_at,
                    last_error_code=error_code,
                    updated_at=now_utc,
                )
            )
            await session.execute(update(u_cls).where(u_cls.user_id == user_id).values(**cfg_vals))
            await session.commit()
            return new_failures, retry_at
    except Exception:
        _log().warning(
            "webhook_delivery_finalize_failed",
            user_id=str(user_id),
            notification_id=str(notification_id),
            target_status=DELIVERY_FAILED,
        )
        return None


async def persist_config_status_values(
    factory: async_sessionmaker[AsyncSession],
    *,
    user_id: UUID,
    values: Mapping[str, Any],
) -> None:
    """Update observability/digest columns on ``user_webhook_configs`` in a short txn."""
    if not values:
        return
    async with factory() as session:
        stmt = (
            update(UserWebhookConfig).where(UserWebhookConfig.user_id == user_id).values(**values)
        )
        await session.execute(stmt)
        await session.commit()


async def load_notification_join_rows(
    session: AsyncSession, notification_ids: Sequence[UUID]
) -> tuple[list[Any], list[Any]]:
    """Fetch Opportunity and Analysis join rows for a batch of notification IDs."""
    if not notification_ids:
        return [], []
    n_cls, r_cls = ent.Notification, ent.Radar
    opp_stmt = (
        select(n_cls, OpportunityScore, OpportunityItem, r_cls.name)
        .join(OpportunityScore, OpportunityScore.id == n_cls.opportunity_score_id)
        .join(OpportunityItem, OpportunityItem.id == OpportunityScore.opportunity_id)
        .join(r_cls, r_cls.id == OpportunityScore.radar_id)
        .where(n_cls.id.in_(notification_ids))
    )
    ana_stmt = (
        select(n_cls, ent.Analysis, ent.Document, r_cls.name, ent.Source.name)
        .join(ent.Analysis, ent.Analysis.id == n_cls.analysis_id)
        .join(ent.Document, ent.Document.id == ent.Analysis.document_id)
        .join(r_cls, r_cls.id == ent.Analysis.radar_id)
        .outerjoin(ent.RawItem, ent.RawItem.id == ent.Document.raw_item_id)
        .outerjoin(ent.Source, ent.Source.id == ent.RawItem.source_id)
        .where(n_cls.id.in_(notification_ids))
    )
    opp_rows = list((await session.execute(opp_stmt)).all())
    ana_rows = list((await session.execute(ana_stmt)).all())
    return opp_rows, ana_rows


async def select_enabled_digest_configs(session: AsyncSession) -> list[UserWebhookConfig]:
    """Return enabled daily-digest webhook configs ordered deterministically by user_id."""
    u_cls = UserWebhookConfig
    stmt = (
        select(u_cls)
        .where(u_cls.enabled.is_(True), u_cls.daily_digest_enabled.is_(True))
        .order_by(u_cls.user_id.asc())
    )
    return list((await session.scalars(stmt)).all())


async def select_digest_notification_ids(
    session: AsyncSession,
    *,
    user_id: UUID,
    last_digest_sent_at: datetime | None,
    since: datetime | None,
    default_cutoff: datetime,
    limit: int,
) -> list[UUID]:
    """Return unread notification IDs inside a user's daily-digest window."""
    n_cls = ent.Notification
    if since is not None:
        tf: Any = n_cls.created_at >= since
    elif last_digest_sent_at is not None:
        aware = (
            last_digest_sent_at
            if last_digest_sent_at.tzinfo is not None
            else last_digest_sent_at.replace(tzinfo=default_cutoff.tzinfo)
        )
        tf = (
            n_cls.created_at > aware
            if aware >= default_cutoff
            else n_cls.created_at >= default_cutoff
        )
    else:
        tf = n_cls.created_at >= default_cutoff
    stmt = (
        select(n_cls.id)
        .where(n_cls.user_id == user_id, n_cls.status == ent.NotificationStatus.UNREAD, tf)
        .order_by(n_cls.created_at.desc(), n_cls.id.desc())
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())
