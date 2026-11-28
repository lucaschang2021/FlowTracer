"""Per-notification webhook alert delivery ledger, atomic claims, and fair scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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


@dataclass(frozen=True, slots=True)
class ClaimedDelivery:
    """Fenced atomic lease and fresh config snapshot for one notification delivery."""

    notification_id: UUID
    user_id: UUID
    attempts: int
    claimed_at: datetime
    config: UserWebhookConfig
    config_provider: str
    config_webhook_url: str = field(repr=False)


def _log() -> Any:
    return structlog.get_logger("app.services.webhook_delivery_store")


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _detach_config(session: AsyncSession, cfg: UserWebhookConfig) -> None:
    expunge = getattr(session, "expunge", None)
    if callable(expunge):
        try:
            expunge(cfg)
        except Exception:
            return


def _claim_fence(claim: ClaimedDelivery) -> tuple[Any, ...]:
    d_cls = WebhookAlertDelivery
    return (
        d_cls.notification_id == claim.notification_id,
        d_cls.status == DELIVERY_CLAIMED,
        d_cls.attempts == claim.attempts,
        d_cls.claimed_at == claim.claimed_at,
    )


def _config_fence(claim: ClaimedDelivery) -> tuple[Any, ...]:
    u_cls = UserWebhookConfig
    return (
        u_cls.user_id == claim.user_id,
        u_cls.provider == claim.config_provider,
        u_cls.webhook_url == claim.config_webhook_url,
        u_cls.enabled.is_(True),
    )


def _log_stale_claim(claim: ClaimedDelivery, target_status: str) -> None:
    _log().info(
        "webhook_delivery_stale_claim_ignored",
        user_id=str(claim.user_id),
        notification_id=str(claim.notification_id),
        attempts=claim.attempts,
        target_status=target_status,
    )


def _log_finalize_failed(claim: ClaimedDelivery, target_status: str) -> None:
    _log().warning(
        "webhook_delivery_finalize_failed",
        user_id=str(claim.user_id),
        notification_id=str(claim.notification_id),
        target_status=target_status,
    )


def _dialect_name(session: AsyncSession) -> str:
    bind = getattr(session, "bind", None)
    if bind is None and callable(get_bind := getattr(session, "get_bind", None)):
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
    return min(cap, base * (1 << min(max(failure_count, 1) - 1, 10)))


async def select_due_alert_rows(
    session: AsyncSession,
    *,
    now_utc: datetime,
    cutoff: datetime,
    batch_size: int,
    stale_claim_seconds: int = DEFAULT_STALE_CLAIM_SECONDS,
) -> list[DueAlertRow]:
    """Select due unread notifications using per-user round-robin window ranking."""
    now_ref, cutoff_ref = _as_utc(now_utc), _as_utc(cutoff)
    stale_before = now_ref - timedelta(seconds=max(1, stale_claim_seconds))
    n_cls, u_cls, d_cls = ent.Notification, UserWebhookConfig, WebhookAlertDelivery
    untracked_window = or_(
        and_(u_cls.alert_window_started_at.is_(None), n_cls.created_at >= cutoff_ref),
        and_(
            u_cls.alert_window_started_at.is_not(None),
            n_cls.created_at > u_cls.alert_window_started_at,
        ),
    )
    due_pred = or_(
        and_(d_cls.notification_id.is_(None), untracked_window),
        and_(
            d_cls.status == DELIVERY_FAILED,
            or_(d_cls.next_attempt_at.is_(None), d_cls.next_attempt_at <= now_ref),
        ),
        and_(d_cls.status == DELIVERY_CLAIMED, d_cls.claimed_at <= stale_before),
    )
    user_rank = (
        func.row_number()
        .over(partition_by=n_cls.user_id, order_by=(n_cls.created_at.asc(), n_cls.id.asc()))
        .label("user_rank")
    )
    ranked = (
        select(
            n_cls.id.label("nid"),
            n_cls.user_id.label("uid"),
            n_cls.created_at.label("created_at"),
            user_rank,
        )
        .join(u_cls, u_cls.user_id == n_cls.user_id)
        .outerjoin(d_cls, d_cls.notification_id == n_cls.id)
        .where(
            u_cls.enabled.is_(True),
            or_(u_cls.alert_backoff_until.is_(None), u_cls.alert_backoff_until <= now_ref),
            n_cls.status == ent.NotificationStatus.UNREAD,
            due_pred,
        )
        .subquery()
    )
    stmt = (
        select(ranked.c.nid, ranked.c.uid, ranked.c.created_at)
        .order_by(ranked.c.user_rank.asc(), ranked.c.created_at.asc(), ranked.c.nid.asc())
        .limit(max(1, batch_size))
    )
    return [DueAlertRow(row[0], row[1], row[2]) for row in (await session.execute(stmt)).all()]


async def _try_insert_or_reclaim(
    session: AsyncSession,
    *,
    notification_id: UUID,
    user_id: UUID,
    claim_now: datetime,
    stale_before: datetime,
) -> int | None:
    d_cls = WebhookAlertDelivery
    insert_fn: Any = sqlite_insert if _dialect_name(session) == "sqlite" else pg_insert
    ins = (
        insert_fn(d_cls)
        .values(
            notification_id=notification_id,
            user_id=user_id,
            status=DELIVERY_CLAIMED,
            attempts=1,
            claimed_at=claim_now,
            next_attempt_at=None,
            delivered_at=None,
            last_error_code=None,
        )
        .on_conflict_do_nothing(index_elements=[d_cls.notification_id])
        .returning(d_cls.attempts)
    )
    if (inserted := (await session.execute(ins)).scalar_one_or_none()) is not None:
        return int(inserted)
    reclaim_pred = or_(
        and_(
            d_cls.status == DELIVERY_FAILED,
            or_(d_cls.next_attempt_at.is_(None), d_cls.next_attempt_at <= claim_now),
        ),
        and_(d_cls.status == DELIVERY_CLAIMED, d_cls.claimed_at <= stale_before),
    )
    reclaim = (
        update(d_cls)
        .where(d_cls.notification_id == notification_id, reclaim_pred)
        .values(
            status=DELIVERY_CLAIMED,
            attempts=d_cls.attempts + 1,
            claimed_at=claim_now,
            next_attempt_at=None,
            updated_at=claim_now,
        )
        .returning(d_cls.attempts)
    )
    reclaimed = (await session.execute(reclaim)).scalar_one_or_none()
    return int(reclaimed) if reclaimed is not None else None


async def claim_alert_delivery(
    factory: async_sessionmaker[AsyncSession],
    *,
    notification_id: UUID,
    user_id: UUID,
    now_utc: datetime,
    stale_claim_seconds: int = DEFAULT_STALE_CLAIM_SECONDS,
    enforce_user_backoff: bool = True,
) -> ClaimedDelivery | None:
    """Freshly verify active config and atomically claim one delivery lease before HTTP I/O."""
    claim_now = _as_utc(now_utc)
    stale_before = claim_now - timedelta(seconds=max(1, stale_claim_seconds))
    try:
        async with factory() as session:
            cfg = await session.get(UserWebhookConfig, user_id)
            if cfg is None or not cfg.enabled:
                return None
            if (
                enforce_user_backoff
                and cfg.alert_backoff_until is not None
                and _as_utc(cfg.alert_backoff_until) > claim_now
            ):
                return None
            provider, webhook_url = cfg.provider, cfg.webhook_url
            _detach_config(session, cfg)
            attempts = await _try_insert_or_reclaim(
                session,
                notification_id=notification_id,
                user_id=user_id,
                claim_now=claim_now,
                stale_before=stale_before,
            )
            await session.commit()
            if attempts is None:
                return None
            return ClaimedDelivery(
                notification_id, user_id, attempts, claim_now, cfg, provider, webhook_url
            )
    except Exception:
        _log().warning(
            "webhook_alert_claim_failed", user_id=str(user_id), notification_id=str(notification_id)
        )
        return None


async def _fence_update_delivery(
    session: AsyncSession,
    claim: ClaimedDelivery,
    *,
    target_status: str,
    values: Mapping[str, Any],
) -> bool:
    d_cls = WebhookAlertDelivery
    updated = (
        await session.execute(
            update(d_cls)
            .where(*_claim_fence(claim))
            .values(status=target_status, **values)
            .returning(d_cls.notification_id)
        )
    ).scalar_one_or_none()
    if updated is None:
        _log_stale_claim(claim, target_status)
        return False
    return True


async def _apply_failure_backoff(
    session: AsyncSession,
    claim: ClaimedDelivery,
    *,
    error_code: str,
    finish_now: datetime,
    anchor_at: datetime | None,
    base_backoff_seconds: int,
    max_backoff_seconds: int,
) -> tuple[int, datetime] | None:
    d_cls, u_cls = WebhookAlertDelivery, UserWebhookConfig
    sel = select(u_cls.consecutive_alert_failures).where(*_config_fence(claim))
    if _dialect_name(session) != "sqlite":
        sel = sel.with_for_update()
    current = (await session.execute(sel)).scalar_one_or_none()
    if current is None:
        return None
    new_failures = int(current) + 1
    delay = compute_backoff_seconds(
        new_failures,
        base_backoff_seconds=base_backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
    )
    retry_at = finish_now + timedelta(seconds=delay)
    cfg_vals: dict[str, Any] = {
        "last_error_code": error_code,
        "consecutive_alert_failures": new_failures,
        "alert_backoff_until": retry_at,
        "updated_at": finish_now,
    }
    if anchor_at is not None:
        cfg_vals["alert_window_started_at"] = func.coalesce(
            u_cls.alert_window_started_at, _as_utc(anchor_at)
        )
    cfg_updated = (
        await session.execute(
            update(u_cls).where(*_config_fence(claim)).values(**cfg_vals).returning(u_cls.user_id)
        )
    ).scalar_one_or_none()
    if cfg_updated is None:
        return None
    await session.execute(
        update(d_cls)
        .where(d_cls.notification_id == claim.notification_id)
        .values(next_attempt_at=retry_at)
    )
    return new_failures, retry_at


async def mark_delivery_succeeded(
    factory: async_sessionmaker[AsyncSession],
    *,
    claim: ClaimedDelivery,
    now_utc: datetime,
    anchor_at: datetime | None = None,
) -> bool:
    """Fenced finalize for delivered alert; ignores stale claims and rotated/disabled configs."""
    finish_now, u_cls = _as_utc(now_utc), UserWebhookConfig
    cfg_vals: dict[str, Any] = {
        "last_sent_at": finish_now,
        "last_error_code": None,
        "consecutive_alert_failures": 0,
        "alert_backoff_until": None,
        "updated_at": finish_now,
    }
    if anchor_at is not None:
        cfg_vals["alert_window_started_at"] = func.coalesce(
            u_cls.alert_window_started_at, _as_utc(anchor_at)
        )
    try:
        async with factory() as session:
            ok = await _fence_update_delivery(
                session,
                claim,
                target_status=DELIVERY_DELIVERED,
                values={
                    "delivered_at": finish_now,
                    "next_attempt_at": None,
                    "last_error_code": None,
                    "updated_at": finish_now,
                },
            )
            if not ok:
                return False
            await session.execute(
                update(u_cls)
                .where(*_config_fence(claim))
                .values(**cfg_vals)
                .returning(u_cls.user_id)
            )
            await session.commit()
            return True
    except Exception:
        _log_finalize_failed(claim, DELIVERY_DELIVERED)
        return False


async def mark_delivery_skipped(
    factory: async_sessionmaker[AsyncSession],
    *,
    claim: ClaimedDelivery,
    now_utc: datetime,
    anchor_at: datetime | None = None,
) -> bool:
    """Fenced finalize for skipped alert without mutating ``last_sent_at`` or error fields."""
    finish_now, u_cls = _as_utc(now_utc), UserWebhookConfig
    try:
        async with factory() as session:
            ok = await _fence_update_delivery(
                session,
                claim,
                target_status=DELIVERY_SKIPPED,
                values={"next_attempt_at": None, "last_error_code": None, "updated_at": finish_now},
            )
            if not ok:
                return False
            if anchor_at is not None:
                await session.execute(
                    update(u_cls)
                    .where(*_config_fence(claim))
                    .values(
                        alert_window_started_at=func.coalesce(
                            u_cls.alert_window_started_at, _as_utc(anchor_at)
                        )
                    )
                    .returning(u_cls.user_id)
                )
            await session.commit()
            return True
    except Exception:
        _log_finalize_failed(claim, DELIVERY_SKIPPED)
        return False


async def mark_delivery_failed(
    factory: async_sessionmaker[AsyncSession],
    *,
    claim: ClaimedDelivery,
    error_code: str,
    now_utc: datetime,
    anchor_at: datetime | None = None,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> tuple[int, datetime] | None:
    """Fenced finalize for failed alert with bounded per-user exponential backoff."""
    finish_now = _as_utc(now_utc)
    try:
        async with factory() as session:
            ok = await _fence_update_delivery(
                session,
                claim,
                target_status=DELIVERY_FAILED,
                values={
                    "next_attempt_at": finish_now,
                    "last_error_code": error_code,
                    "updated_at": finish_now,
                },
            )
            if not ok:
                return None
            result = await _apply_failure_backoff(
                session,
                claim,
                error_code=error_code,
                finish_now=finish_now,
                anchor_at=anchor_at,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            await session.commit()
            return result
    except Exception:
        _log_finalize_failed(claim, DELIVERY_FAILED)
        return None


async def persist_config_status_values(
    factory: async_sessionmaker[AsyncSession],
    *,
    user_id: UUID,
    values: Mapping[str, Any],
    expected_provider: str | None = None,
    expected_webhook_url: str | None = None,
    require_enabled: bool = False,
    require_digest_enabled: bool = False,
) -> bool:
    """Fenced update of observability/digest columns on ``user_webhook_configs``."""
    if not values:
        return True
    u_cls = UserWebhookConfig
    predicates: list[Any] = [u_cls.user_id == user_id]
    if expected_provider is not None:
        predicates.append(u_cls.provider == expected_provider)
    if expected_webhook_url is not None:
        predicates.append(u_cls.webhook_url == expected_webhook_url)
    if require_enabled:
        predicates.append(u_cls.enabled.is_(True))
    if require_digest_enabled:
        predicates.append(u_cls.daily_digest_enabled.is_(True))
    async with factory() as session:
        stmt = update(u_cls).where(*predicates).values(**values).returning(u_cls.user_id)
        updated = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        return updated is not None


async def load_fresh_digest_config(
    session: AsyncSession, user_id: UUID
) -> tuple[UserWebhookConfig, str, str] | None:
    """Reload one user's active daily-digest config and snapshot its target identity."""
    cfg = await session.get(UserWebhookConfig, user_id)
    if cfg is None or not cfg.enabled or not cfg.daily_digest_enabled:
        return None
    provider, webhook_url = cfg.provider, cfg.webhook_url
    _detach_config(session, cfg)
    return cfg, provider, webhook_url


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
        tf: Any = n_cls.created_at >= _as_utc(since)
    elif last_digest_sent_at is not None:
        aware = _as_utc(last_digest_sent_at)
        cutoff_ref = _as_utc(default_cutoff)
        tf = n_cls.created_at > aware if aware >= cutoff_ref else n_cls.created_at >= cutoff_ref
    else:
        tf = n_cls.created_at >= _as_utc(default_cutoff)
    stmt = (
        select(n_cls.id)
        .where(n_cls.user_id == user_id, n_cls.status == ent.NotificationStatus.UNREAD, tf)
        .order_by(n_cls.created_at.desc(), n_cls.id.desc())
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())
