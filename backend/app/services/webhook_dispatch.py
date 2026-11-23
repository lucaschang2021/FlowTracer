"""Background Webhook alert and daily digest dispatch service."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.entities import (
    Analysis,
    Document,
    Notification,
    NotificationStatus,
    Radar,
    RawItem,
    Source,
)
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig
from app.services.webhook_push import (
    MAX_DIGEST_ITEMS,
    AlertItem,
    DailyDigest,
    WebhookDeliveryResult,
    WebhookError,
    WebhookLanguage,
    WebhookProvider,
    WebhookPushService,
    WebhookTarget,
)

DEFAULT_DIGEST_WINDOW_HOURS, DEFAULT_ALERT_LOOKBACK_MINUTES = 24, 15
DEFAULT_ALERT_BATCH_SIZE, MAX_ERROR_CODE_CHARS = 50, 80
_SAFE_CODE_RE = re.compile(r"[^a-z0-9_.-]+")
_AMENDMENT_HINTS = ("更正", "变更", "补充公告", "修改公告", "amendment", "addendum", "corrigendum")
_EXTENSION_HINTS = ("延期", "顺延", "extended", "deadline extension")
_CLOSED_HINTS = ("终止公告", "废标", "流标", "cancelled", "withdrawn")


class WebhookConfigRecord(Protocol):
    """Duck-typed view of ``UserWebhookConfig`` for offline testability."""

    user_id: UUID
    provider: str
    webhook_url: str
    language: str
    enabled: bool
    min_score: int
    daily_digest_enabled: bool
    last_sent_at: datetime | None
    last_error_code: str | None


class WebhookSender(Protocol):
    """Injectable transport-level webhook sender (defaults to ``WebhookPushService``)."""

    async def send_alert(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult: ...

    async def send_daily_digest(
        self, target: WebhookTarget, digest: DailyDigest
    ) -> WebhookDeliveryResult: ...


StatusUpdater = Callable[[UUID, datetime | None, str | None], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class AlertCandidate:
    """Bounded, normalized facts for one notification eligible for webhook push."""

    notification_id: UUID
    user_id: UUID
    item: AlertItem
    radar_name: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AlertDispatchOutcome:
    """Safe outcome of one single-notification or digest webhook attempt."""

    delivered: bool
    skipped_reason: str | None = None
    status_code: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class DigestDispatchSummary:
    """Aggregate safe counts for a daily webhook digest sweep."""

    users_checked: int = 0
    digests_sent: int = 0
    users_skipped: int = 0
    users_failed: int = 0


def sanitize_error_code(raw_code: str | None) -> str:
    """Return a bounded ASCII machine error code safe for DB storage and logs."""
    cleaned = _SAFE_CODE_RE.sub("_", (raw_code or "").strip().lower()).strip("_")
    return (cleaned or "webhook_dispatch_error")[:MAX_ERROR_CODE_CHARS]


def normalize_language(raw: str | None) -> WebhookLanguage:
    value = (raw or "").strip().lower()
    return "zh" if value == "zh" else ("en" if value == "en" else "bilingual")


def target_from_config(config: WebhookConfigRecord) -> WebhookTarget:
    """Convert a stored config record into a redacted ``WebhookTarget``."""
    try:
        provider = WebhookProvider((config.provider or "").strip().lower())
    except ValueError:
        raise WebhookError("invalid_provider", "Unsupported provider", retryable=False) from None
    url = (config.webhook_url or "").strip()
    if not url:
        raise WebhookError("invalid_webhook_url", "Webhook URL is empty", retryable=False)
    return WebhookTarget(provider=provider, url=url, language=normalize_language(config.language))


def extract_change_indicator(
    metadata: Mapping[str, Any] | None, *, title: str = "", reason: str = ""
) -> str | None:
    """Derive a concise change indicator from metadata flags or notice wording."""
    if isinstance(metadata, Mapping):
        explicit = metadata.get("change_indicator")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()[:48]
        if metadata.get("deadline_extended") is True:
            return "deadline_extended"
        if metadata.get("amendment_detected") is True or metadata.get("is_amended") is True:
            return "amended"
        if metadata.get("material_change") is True:
            return "material_change"
    haystack = f"{title} {reason}".casefold()
    if any(token in haystack for token in _CLOSED_HINTS):
        return "closed"
    if any(token in haystack for token in _EXTENSION_HINTS):
        return "deadline_extended"
    if any(token in haystack for token in _AMENDMENT_HINTS):
        return "amended"
    return None


def alert_item_from_candidate(candidate: AlertCandidate) -> AlertItem:
    """Return the bounded ``webhook_push.AlertItem`` carried by an ``AlertCandidate``."""
    return candidate.item


def _utc_timestamp(value: datetime | date | str | None) -> float | None:
    if not isinstance(value, datetime):
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.timestamp()


def sort_digest_candidates(
    candidates: Sequence[AlertCandidate], *, limit: int = MAX_DIGEST_ITEMS
) -> tuple[AlertCandidate, ...]:
    """Sort candidates by score DESC, soonest deadline ASC, newest created_at DESC."""

    def _key(cand: AlertCandidate) -> tuple[Decimal, int, float, float, str]:
        due_ts = _utc_timestamp(cand.item.deadline)
        created_ts = _utc_timestamp(cand.created_at) or 0.0
        return (
            -cand.item.score,
            0 if due_ts is not None else 1,
            due_ts if due_ts is not None else float("inf"),
            -created_ts,
            str(cand.notification_id),
        )

    return tuple(sorted(candidates, key=_key)[: max(1, min(limit, MAX_DIGEST_ITEMS))])


def build_daily_digest(
    candidates: Sequence[AlertCandidate],
    *,
    digest_date: date,
    radar_name: str | None = None,
    total_evaluated: int | None = None,
    max_items: int = MAX_DIGEST_ITEMS,
) -> DailyDigest:
    """Build a bounded bilingual ``DailyDigest`` from qualifying notification candidates."""
    ordered = sort_digest_candidates(candidates, limit=max_items)
    names = {c.radar_name.strip() for c in candidates if c.radar_name.strip()}
    default_name = next(iter(names)) if len(names) == 1 else "FlowTracer Policy & Tender Radar"
    high_priority = sum(1 for c in candidates if c.item.score >= Decimal("85"))
    changed = sum(
        1
        for c in candidates
        if c.item.change_indicator and c.item.change_indicator.strip().lower() not in {"", "new"}
    )
    return DailyDigest(
        digest_date=digest_date,
        radar_name=radar_name or default_name,
        items=tuple(c.item for c in ordered),
        total_evaluated=len(candidates) if total_evaluated is None else total_evaluated,
        high_priority_count=high_priority,
        changed_count=changed,
    )


def extract_candidate_from_opportunity(
    notif: Notification, score: OpportunityScore, item: OpportunityItem, *, radar_name: str = ""
) -> AlertCandidate | None:
    """Convert an Opportunity-backed Notification join row to an ``AlertCandidate``."""
    if score.overall_score is None:
        return None
    meta = item.client_metadata if isinstance(item.client_metadata, Mapping) else {}
    agency = str(meta.get("issuing_agency") or item.platform or radar_name or "").strip()
    summary = notif.reason or score.reason or notif.content
    alert_item = AlertItem(
        title=item.title or notif.title,
        source_url=notif.url or item.source_url,
        score=score.overall_score,
        recommendation=score.recommendation,
        agency_or_source=agency,
        category=str(meta.get("notice_type") or item.profile_version or "opportunity").strip(),
        region=str(meta.get("region") or "").strip(),
        deadline=item.deadline,
        budget_min=item.budget_min,
        budget_max=item.budget_max,
        currency=item.currency.strip() if item.currency else None,
        change_indicator=extract_change_indicator(meta, title=item.title, reason=summary),
        summary=summary,
    )
    return AlertCandidate(notif.id, notif.user_id, alert_item, radar_name, notif.created_at)


def extract_candidate_from_analysis(
    notif: Notification,
    analysis: Analysis,
    doc: Document,
    *,
    radar_name: str = "",
    source_name: str = "",
) -> AlertCandidate | None:
    """Convert an Analysis-backed Notification join row to an ``AlertCandidate``."""
    if analysis.radar_score is None:
        return None
    rec = analysis.recommendation.value if analysis.recommendation is not None else "monitor"
    summary = analysis.summary or notif.reason or notif.content
    title = doc.title or notif.title
    alert_item = AlertItem(
        title=title,
        source_url=notif.url or doc.canonical_url,
        score=analysis.radar_score,
        recommendation=rec,
        agency_or_source=source_name or radar_name,
        category=analysis.category or "",
        change_indicator=extract_change_indicator(None, title=title, reason=summary),
        summary=summary,
    )
    return AlertCandidate(notif.id, notif.user_id, alert_item, radar_name, notif.created_at)


async def _apply_status(
    config: WebhookConfigRecord,
    persist_status: StatusUpdater | None,
    *,
    sent_at: datetime | None,
    error_code: str | None,
) -> None:
    try:
        if persist_status is not None:
            await persist_status(config.user_id, sent_at, error_code)
            return
        if sent_at is not None:
            config.last_sent_at = sent_at
        config.last_error_code = error_code
    except Exception:
        structlog.get_logger("app.services.webhook_dispatch").warning(
            "webhook_status_persist_failed",
            user_id=str(config.user_id),
            error_code=error_code or "status_persist_error",
        )


async def _execute_send(
    config: WebhookConfigRecord,
    send_op: Callable[[WebhookTarget], Awaitable[WebhookDeliveryResult]],
    *,
    event_kind: str,
    persist_status: StatusUpdater | None,
    now: datetime,
    extra_log: Mapping[str, Any],
) -> AlertDispatchOutcome:
    log = structlog.get_logger("app.services.webhook_dispatch")
    uid = str(config.user_id)
    try:
        result = await send_op(target_from_config(config))
    except WebhookError as exc:
        code = sanitize_error_code(exc.code)
        await _apply_status(config, persist_status, sent_at=None, error_code=code)
        log.warning(
            f"webhook_{event_kind}_dispatch_failed",
            user_id=uid,
            error_code=code,
            status_code=exc.status_code,
            retryable=exc.retryable,
            **extra_log,
        )
        return AlertDispatchOutcome(False, status_code=exc.status_code, error_code=code)
    except Exception:
        code = "webhook_dispatch_error"
        await _apply_status(config, persist_status, sent_at=None, error_code=code)
        log.warning(
            f"webhook_{event_kind}_dispatch_failed", user_id=uid, error_code=code, **extra_log
        )
        return AlertDispatchOutcome(False, error_code=code)

    await _apply_status(config, persist_status, sent_at=now, error_code=None)
    log.info(
        f"webhook_{event_kind}_dispatched",
        user_id=uid,
        provider=result.provider.value,
        status_code=result.status_code,
        **extra_log,
    )
    return AlertDispatchOutcome(True, status_code=result.status_code)


async def dispatch_alert_for_notification(
    config: WebhookConfigRecord,
    candidate: AlertCandidate,
    *,
    sender: WebhookSender | None = None,
    persist_status: StatusUpdater | None = None,
    now: datetime | None = None,
) -> AlertDispatchOutcome:
    """Gate, format, and dispatch one webhook alert without raising or rolling back facts."""
    if not config.enabled:
        return AlertDispatchOutcome(False, skipped_reason="disabled")
    if candidate.item.score < Decimal(config.min_score):
        return AlertDispatchOutcome(False, skipped_reason="below_min_score")
    active: WebhookSender = sender if sender is not None else WebhookPushService()
    return await _execute_send(
        config,
        lambda target: active.send_alert(target, candidate.item),
        event_kind="alert",
        persist_status=persist_status,
        now=now or datetime.now(UTC),
        extra_log={"notification_id": str(candidate.notification_id)},
    )


async def dispatch_digest_for_user(
    config: WebhookConfigRecord,
    candidates: Sequence[AlertCandidate],
    *,
    sender: WebhookSender | None = None,
    persist_status: StatusUpdater | None = None,
    now: datetime | None = None,
    max_items: int = MAX_DIGEST_ITEMS,
) -> AlertDispatchOutcome:
    """Gate, build, and send one user's bilingual daily digest safely."""
    if not config.enabled or not config.daily_digest_enabled:
        return AlertDispatchOutcome(False, skipped_reason="disabled")
    qualifying = [c for c in candidates if c.item.score >= Decimal(config.min_score)]
    if not qualifying:
        return AlertDispatchOutcome(False, skipped_reason="no_items")
    active: WebhookSender = sender if sender is not None else WebhookPushService()
    timestamp = now or datetime.now(UTC)
    digest = build_daily_digest(
        qualifying,
        digest_date=timestamp.date(),
        total_evaluated=len(candidates),
        max_items=max_items,
    )
    return await _execute_send(
        config,
        lambda target: active.send_daily_digest(target, digest),
        event_kind="digest",
        persist_status=persist_status,
        now=timestamp,
        extra_log={"item_count": len(digest.items)},
    )


def _build_status_persister(factory: async_sessionmaker[AsyncSession]) -> StatusUpdater:
    async def _persist(user_id: UUID, sent_at: datetime | None, error_code: str | None) -> None:
        values: dict[str, Any] = {"last_error_code": error_code}
        if sent_at is not None:
            values["last_sent_at"] = sent_at
        async with factory() as session:
            await session.execute(
                update(UserWebhookConfig)
                .where(UserWebhookConfig.user_id == user_id)
                .values(**values)
            )
            await session.commit()

    return _persist


async def _load_candidates_for_notifications(
    session: AsyncSession, notification_ids: Sequence[UUID]
) -> list[AlertCandidate]:
    if not notification_ids:
        return []
    candidates: list[AlertCandidate] = []
    opp_stmt = (
        select(Notification, OpportunityScore, OpportunityItem, Radar.name)
        .join(OpportunityScore, OpportunityScore.id == Notification.opportunity_score_id)
        .join(OpportunityItem, OpportunityItem.id == OpportunityScore.opportunity_id)
        .join(Radar, Radar.id == OpportunityScore.radar_id)
        .where(Notification.id.in_(notification_ids))
    )
    for notif, opp_score, opp_item, rname in (await session.execute(opp_stmt)).all():
        if cand := extract_candidate_from_opportunity(
            notif, opp_score, opp_item, radar_name=str(rname or "")
        ):
            candidates.append(cand)
    ana_stmt = (
        select(Notification, Analysis, Document, Radar.name, Source.name)
        .join(Analysis, Analysis.id == Notification.analysis_id)
        .join(Document, Document.id == Analysis.document_id)
        .join(Radar, Radar.id == Analysis.radar_id)
        .outerjoin(RawItem, RawItem.id == Document.raw_item_id)
        .outerjoin(Source, Source.id == RawItem.source_id)
        .where(Notification.id.in_(notification_ids))
    )
    for notif, analysis, doc, rname, sname in (await session.execute(ana_stmt)).all():
        if cand := extract_candidate_from_analysis(
            notif, analysis, doc, radar_name=str(rname or ""), source_name=str(sname or "")
        ):
            candidates.append(cand)
    return candidates


async def dispatch_webhook_alert_by_notification_id(
    factory: async_sessionmaker[AsyncSession],
    notification_id: UUID,
    *,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
) -> AlertDispatchOutcome:
    """Load one notification and its user's webhook config, then deliver outside DB txn."""
    async with factory() as session:
        notif = await session.get(Notification, notification_id)
        if notif is None:
            return AlertDispatchOutcome(False, skipped_reason="not_found")
        config = await session.get(UserWebhookConfig, notif.user_id)
        if config is None:
            return AlertDispatchOutcome(False, skipped_reason="not_configured")
        candidates = await _load_candidates_for_notifications(session, [notif.id])
    if not candidates:
        return AlertDispatchOutcome(False, skipped_reason="not_found")
    return await dispatch_alert_for_notification(
        config,
        candidates[0],
        sender=sender,
        persist_status=_build_status_persister(factory),
        now=now,
    )


async def dispatch_recent_notification_alerts(
    factory: async_sessionmaker[AsyncSession],
    *,
    lookback_minutes: int = DEFAULT_ALERT_LOOKBACK_MINUTES,
    batch_size: int = DEFAULT_ALERT_BATCH_SIZE,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
) -> int:
    """Push newly created unread notifications for users with enabled webhooks."""
    now_utc = now or datetime.now(UTC)
    cutoff = now_utc - timedelta(minutes=max(1, lookback_minutes))
    stmt = (
        select(Notification.id, UserWebhookConfig)
        .join(UserWebhookConfig, UserWebhookConfig.user_id == Notification.user_id)
        .where(
            UserWebhookConfig.enabled.is_(True),
            Notification.status == NotificationStatus.UNREAD,
            Notification.created_at >= cutoff,
            or_(
                UserWebhookConfig.last_sent_at.is_(None),
                Notification.created_at > UserWebhookConfig.last_sent_at,
            ),
        )
        .order_by(Notification.created_at.asc(), Notification.id.asc())
        .limit(max(1, batch_size))
    )
    try:
        async with factory() as session:
            rows = (await session.execute(stmt)).all()
            if not rows:
                return 0
            config_by_user = {cfg.user_id: cfg for _, cfg in rows}
            candidates = await _load_candidates_for_notifications(session, [nid for nid, _ in rows])
    except Exception:
        structlog.get_logger("app.services.webhook_dispatch").warning(
            "webhook_recent_alert_query_failed"
        )
        return 0
    candidates.sort(key=lambda c: (_utc_timestamp(c.created_at) or 0.0, str(c.notification_id)))
    persist = _build_status_persister(factory)
    delivered = 0
    for candidate in candidates:
        cfg = config_by_user.get(candidate.user_id)
        if cfg is None:
            continue
        outcome = await dispatch_alert_for_notification(
            cfg, candidate, sender=sender, persist_status=persist, now=now_utc
        )
        if outcome.delivered:
            delivered += 1
    return delivered


async def dispatch_daily_digests(
    factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int = DEFAULT_DIGEST_WINDOW_HOURS,
    max_items_per_user: int = MAX_DIGEST_ITEMS,
    since: datetime | None = None,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
) -> DigestDispatchSummary:
    """Sweep users with enabled daily digests and push bounded bilingual summaries."""
    now_utc = now or datetime.now(UTC)
    cutoff = since if since is not None else now_utc - timedelta(hours=max(1, window_hours))
    cfg_stmt = (
        select(UserWebhookConfig)
        .where(
            UserWebhookConfig.enabled.is_(True),
            UserWebhookConfig.daily_digest_enabled.is_(True),
        )
        .order_by(UserWebhookConfig.user_id.asc())
    )
    async with factory() as session:
        configs = list((await session.scalars(cfg_stmt)).all())
    if not configs:
        return DigestDispatchSummary()

    persist = _build_status_persister(factory)
    log = structlog.get_logger("app.services.webhook_dispatch")
    sent, skipped, failed = 0, 0, 0
    for config in configs:
        notif_stmt = (
            select(Notification.id)
            .where(
                Notification.user_id == config.user_id,
                Notification.status == NotificationStatus.UNREAD,
                Notification.created_at >= cutoff,
            )
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(max(20, max_items_per_user * 4))
        )
        try:
            async with factory() as session:
                notif_ids = list((await session.scalars(notif_stmt)).all())
                candidates = await _load_candidates_for_notifications(session, notif_ids)
        except Exception:
            failed += 1
            log.warning("webhook_digest_query_failed", user_id=str(config.user_id))
            continue
        outcome = await dispatch_digest_for_user(
            config,
            candidates,
            sender=sender,
            persist_status=persist,
            now=now_utc,
            max_items=max_items_per_user,
        )
        if outcome.delivered:
            sent += 1
        elif outcome.skipped_reason is not None:
            skipped += 1
        else:
            failed += 1
    return DigestDispatchSummary(len(configs), sent, skipped, failed)
