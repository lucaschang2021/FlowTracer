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
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import entities as ent
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig
from app.services import webhook_push as wp

DEFAULT_DIGEST_WINDOW_HOURS, DEFAULT_ALERT_LOOKBACK_MINUTES = 24, 24 * 60
DEFAULT_ALERT_BATCH_SIZE, MAX_ERROR_CODE_CHARS = 50, 80
_SAFE_CODE_RE = re.compile(r"[^a-z0-9_.-]+")
_META_CHANGE_RULES = (
    (("deadline_extended",), "deadline_extended"),
    (("amendment_detected", "is_amended"), "amended"),
    (("material_change",), "material_change"),
)
_TEXT_CHANGE_RULES = (
    (("终止公告", "废标", "流标", "cancelled", "withdrawn"), "closed"),
    (("延期", "顺延", "extended", "deadline extension"), "deadline_extended"),
    (("更正", "变更", "补充公告", "修改公告", "amendment", "addendum", "corrigendum"), "amended"),
)


class WebhookConfigRecord(Protocol):
    user_id: UUID
    provider: str
    webhook_url: str
    language: str
    enabled: bool
    min_score: int
    daily_digest_enabled: bool
    last_sent_at: datetime | None
    last_error_code: str | None
    last_alert_cursor_at: datetime | None
    last_alert_cursor_id: UUID | None
    last_digest_sent_at: datetime | None


class WebhookSender(Protocol):
    async def send_alert(
        self, target: wp.WebhookTarget, item: wp.AlertItem
    ) -> wp.WebhookDeliveryResult: ...
    async def send_daily_digest(
        self, target: wp.WebhookTarget, digest: wp.DailyDigest
    ) -> wp.WebhookDeliveryResult: ...


@dataclass(frozen=True, slots=True)
class WebhookStatusPatch:
    sent_at: datetime | None = None
    clear_error: bool = False
    error_code: str | None = None
    alert_cursor_at: datetime | None = None
    alert_cursor_id: UUID | None = None
    digest_sent_at: datetime | None = None

    def to_values(self) -> dict[str, Any]:
        vals: dict[str, Any] = {}
        if self.sent_at is not None:
            vals["last_sent_at"] = self.sent_at
        if self.clear_error or self.error_code is not None:
            vals["last_error_code"] = None if self.clear_error else self.error_code
        if self.alert_cursor_at is not None:
            vals["last_alert_cursor_at"] = self.alert_cursor_at
            vals["last_alert_cursor_id"] = self.alert_cursor_id
        if self.digest_sent_at is not None:
            vals["last_digest_sent_at"] = self.digest_sent_at
        return vals


StatusUpdater = Callable[[UUID, WebhookStatusPatch], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class AlertCandidate:
    notification_id: UUID
    user_id: UUID
    item: wp.AlertItem
    radar_name: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AlertDispatchOutcome:
    delivered: bool
    skipped_reason: str | None = None
    status_code: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class DigestDispatchSummary:
    users_checked: int = 0
    digests_sent: int = 0
    users_skipped: int = 0
    users_failed: int = 0


def sanitize_error_code(raw_code: str | None) -> str:
    """Return a bounded ASCII machine error code safe for DB storage and logs."""
    cleaned = _SAFE_CODE_RE.sub("_", (raw_code or "").strip().lower()).strip("_")
    return (cleaned or "webhook_dispatch_error")[:MAX_ERROR_CODE_CHARS]


def normalize_language(raw: str | None) -> wp.WebhookLanguage:
    value = (raw or "").strip().lower()
    return "zh" if value == "zh" else ("en" if value == "en" else "bilingual")


def target_from_config(config: WebhookConfigRecord) -> wp.WebhookTarget:
    """Convert a stored config record into a redacted ``WebhookTarget``."""
    try:
        provider = wp.WebhookProvider((config.provider or "").strip().lower())
    except ValueError:
        raise wp.WebhookError("invalid_provider", "Unsupported provider", retryable=False) from None
    url = (config.webhook_url or "").strip()
    if not url:
        raise wp.WebhookError("invalid_webhook_url", "Webhook URL is empty", retryable=False)
    return wp.WebhookTarget(
        provider=provider, url=url, language=normalize_language(config.language)
    )


def _log() -> Any:
    return structlog.get_logger("app.services.webhook_dispatch")


def extract_change_indicator(
    metadata: Mapping[str, Any] | None, *, title: str = "", reason: str = ""
) -> str | None:
    """Derive a concise change indicator from metadata flags or notice wording."""
    if isinstance(metadata, Mapping):
        explicit = metadata.get("change_indicator")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()[:48]
        for keys, label in _META_CHANGE_RULES:
            if any(metadata.get(k) is True for k in keys):
                return label
    haystack = f"{title} {reason}".casefold()
    return next(
        (lbl for hints, lbl in _TEXT_CHANGE_RULES if any(t in haystack for t in hints)), None
    )


def alert_item_from_candidate(candidate: AlertCandidate) -> wp.AlertItem:
    return candidate.item


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _utc_timestamp(value: datetime | date | str | None) -> float | None:
    return _as_utc(value).timestamp() if isinstance(value, datetime) else None


def sort_digest_candidates(
    candidates: Sequence[AlertCandidate], *, limit: int = wp.MAX_DIGEST_ITEMS
) -> tuple[AlertCandidate, ...]:
    """Sort candidates by score DESC, soonest deadline ASC, newest created_at DESC."""

    def _key(c: AlertCandidate) -> tuple[Decimal, int, float, float, str]:
        d = _utc_timestamp(c.item.deadline)
        return (
            -c.item.score,
            int(d is None),
            float("inf") if d is None else d,
            -(_utc_timestamp(c.created_at) or 0.0),
            str(c.notification_id),
        )

    return tuple(sorted(candidates, key=_key)[: max(1, min(limit, wp.MAX_DIGEST_ITEMS))])


def build_daily_digest(
    candidates: Sequence[AlertCandidate],
    *,
    digest_date: date,
    radar_name: str | None = None,
    total_evaluated: int | None = None,
    max_items: int = wp.MAX_DIGEST_ITEMS,
) -> wp.DailyDigest:
    """Build a bounded bilingual ``DailyDigest`` from qualifying notification candidates."""
    ordered = sort_digest_candidates(candidates, limit=max_items)
    names = {c.radar_name.strip() for c in candidates if c.radar_name.strip()}
    default_name = next(iter(names)) if len(names) == 1 else "FlowTracer Policy & Tender Radar"
    total = len(candidates) if total_evaluated is None else total_evaluated
    high = sum(1 for c in candidates if c.item.score >= Decimal("85"))
    chg = sum(
        1 for c in candidates if (c.item.change_indicator or "").strip().lower() not in {"", "new"}
    )
    return wp.DailyDigest(
        digest_date, radar_name or default_name, tuple(c.item for c in ordered), total, high, chg
    )


def extract_candidate_from_opportunity(
    notif: ent.Notification, score: OpportunityScore, item: OpportunityItem, *, radar_name: str = ""
) -> AlertCandidate | None:
    if score.overall_score is None:
        return None
    m = item.client_metadata if isinstance(item.client_metadata, Mapping) else {}
    s = notif.reason or score.reason or notif.content
    ag = str(m.get("issuing_agency") or item.platform or radar_name or "").strip()
    cat = str(m.get("notice_type") or item.profile_version or "opportunity").strip()
    reg, cur = str(m.get("region") or "").strip(), item.currency.strip() if item.currency else None
    chg = extract_change_indicator(m, title=item.title, reason=s)
    ai = wp.AlertItem(
        item.title or notif.title,
        notif.url or item.source_url,
        score.overall_score,
        score.recommendation,
        ag,
        cat,
        reg,
        item.deadline,
        item.budget_min,
        item.budget_max,
        cur,
        chg,
        s,
    )
    return AlertCandidate(notif.id, notif.user_id, ai, radar_name, notif.created_at)


def extract_candidate_from_analysis(
    notif: ent.Notification,
    analysis: ent.Analysis,
    doc: ent.Document,
    *,
    radar_name: str = "",
    source_name: str = "",
) -> AlertCandidate | None:
    if analysis.radar_score is None:
        return None
    rec = analysis.recommendation.value if analysis.recommendation is not None else "monitor"
    s, t = analysis.summary or notif.reason or notif.content, doc.title or notif.title
    chg = extract_change_indicator(None, title=t, reason=s)
    ai = wp.AlertItem(
        t,
        notif.url or doc.canonical_url,
        analysis.radar_score,
        rec,
        source_name or radar_name,
        analysis.category or "",
        change_indicator=chg,
        summary=s,
    )
    return AlertCandidate(notif.id, notif.user_id, ai, radar_name, notif.created_at)


async def _apply_status(
    config: WebhookConfigRecord, persist: StatusUpdater | None, patch: WebhookStatusPatch
) -> bool:
    values = patch.to_values()
    if not values:
        return True
    try:
        if persist is not None:
            await persist(config.user_id, patch)
        for field, val in values.items():
            setattr(config, field, val)
        return True
    except Exception:
        err = patch.error_code or "status_persist_error"
        _log().warning("webhook_status_persist_failed", user_id=str(config.user_id), error_code=err)
        return False


async def _execute_send(
    config: WebhookConfigRecord,
    send_op: Callable[[wp.WebhookTarget], Awaitable[wp.WebhookDeliveryResult]],
    *,
    kind: str,
    persist: StatusUpdater | None,
    success_patch: WebhookStatusPatch,
    extra_log: Mapping[str, Any],
) -> AlertDispatchOutcome:
    log, uid = _log(), str(config.user_id)
    try:
        res = await send_op(target_from_config(config))
        if not res.delivered:
            raise wp.WebhookError(
                "webhook_delivery_failed",
                "Webhook delivery returned delivered=False",
                retryable=True,
                status_code=res.status_code,
            )
    except Exception as exc:
        if isinstance(exc, wp.WebhookError):
            code, sc = sanitize_error_code(exc.code), exc.status_code
            extra: dict[str, Any] = {"status_code": sc, "retryable": exc.retryable}
        else:
            code, sc, extra = "webhook_dispatch_error", None, {}
        await _apply_status(config, persist, WebhookStatusPatch(error_code=code))
        log.warning(
            f"webhook_{kind}_dispatch_failed", user_id=uid, error_code=code, **extra, **extra_log
        )
        return AlertDispatchOutcome(False, status_code=sc, error_code=code)
    await _apply_status(config, persist, success_patch)
    info = {"user_id": uid, "provider": res.provider.value, "status_code": res.status_code}
    log.info(f"webhook_{kind}_dispatched", **info, **extra_log)
    return AlertDispatchOutcome(True, status_code=res.status_code)


async def dispatch_alert_for_notification(
    config: WebhookConfigRecord,
    candidate: AlertCandidate,
    *,
    sender: WebhookSender | None = None,
    persist_status: StatusUpdater | None = None,
    now: datetime | None = None,
    alert_cursor: tuple[datetime, UUID] | None = None,
) -> AlertDispatchOutcome:
    """Gate, format, and dispatch one webhook alert without raising or rolling back facts."""
    if not config.enabled:
        return AlertDispatchOutcome(False, skipped_reason="disabled")
    c_at, c_id = alert_cursor if alert_cursor is not None else (None, None)
    if candidate.item.score < Decimal(config.min_score):
        if c_at is not None:
            await _apply_status(
                config, persist_status, WebhookStatusPatch(None, False, None, c_at, c_id)
            )
        return AlertDispatchOutcome(False, skipped_reason="below_min_score")
    active: WebhookSender = sender if sender is not None else wp.WebhookPushService()
    patch = WebhookStatusPatch(now or datetime.now(UTC), True, None, c_at, c_id)
    return await _execute_send(
        config,
        lambda t: active.send_alert(t, candidate.item),
        kind="alert",
        persist=persist_status,
        success_patch=patch,
        extra_log={"notification_id": str(candidate.notification_id)},
    )


async def dispatch_digest_for_user(
    config: WebhookConfigRecord,
    candidates: Sequence[AlertCandidate],
    *,
    sender: WebhookSender | None = None,
    persist_status: StatusUpdater | None = None,
    now: datetime | None = None,
    max_items: int = wp.MAX_DIGEST_ITEMS,
) -> AlertDispatchOutcome:
    """Gate, build, and send one user's bilingual daily digest safely."""
    if not config.enabled or not config.daily_digest_enabled:
        return AlertDispatchOutcome(False, skipped_reason="disabled")
    qualifying = [c for c in candidates if c.item.score >= Decimal(config.min_score)]
    if not qualifying:
        return AlertDispatchOutcome(False, skipped_reason="no_items")
    active: WebhookSender = sender if sender is not None else wp.WebhookPushService()
    ts = now or datetime.now(UTC)
    digest = build_daily_digest(
        qualifying, digest_date=ts.date(), total_evaluated=len(candidates), max_items=max_items
    )
    patch = WebhookStatusPatch(sent_at=ts, clear_error=True, digest_sent_at=ts)
    return await _execute_send(
        config,
        lambda t: active.send_daily_digest(t, digest),
        kind="digest",
        persist=persist_status,
        success_patch=patch,
        extra_log={"item_count": len(digest.items)},
    )


def _build_status_persister(factory: async_sessionmaker[AsyncSession]) -> StatusUpdater:
    async def _persist(user_id: UUID, patch: WebhookStatusPatch) -> None:
        values = patch.to_values()
        if not values:
            return
        async with factory() as session:
            stmt = (
                update(UserWebhookConfig)
                .where(UserWebhookConfig.user_id == user_id)
                .values(**values)
            )
            await session.execute(stmt)
            await session.commit()

    return _persist


async def _load_candidates_for_notifications(
    session: AsyncSession, notification_ids: Sequence[UUID]
) -> list[AlertCandidate]:
    if not notification_ids:
        return []
    out: list[AlertCandidate] = []
    n_cls, r_cls = ent.Notification, ent.Radar
    opp_stmt = (
        select(n_cls, OpportunityScore, OpportunityItem, r_cls.name)
        .join(OpportunityScore, OpportunityScore.id == n_cls.opportunity_score_id)
        .join(OpportunityItem, OpportunityItem.id == OpportunityScore.opportunity_id)
        .join(r_cls, r_cls.id == OpportunityScore.radar_id)
        .where(n_cls.id.in_(notification_ids))
    )
    for n, s, item, rname in (await session.execute(opp_stmt)).all():
        if cand := extract_candidate_from_opportunity(n, s, item, radar_name=str(rname or "")):
            out.append(cand)
    ana_stmt = (
        select(n_cls, ent.Analysis, ent.Document, r_cls.name, ent.Source.name)
        .join(ent.Analysis, ent.Analysis.id == n_cls.analysis_id)
        .join(ent.Document, ent.Document.id == ent.Analysis.document_id)
        .join(r_cls, r_cls.id == ent.Analysis.radar_id)
        .outerjoin(ent.RawItem, ent.RawItem.id == ent.Document.raw_item_id)
        .outerjoin(ent.Source, ent.Source.id == ent.RawItem.source_id)
        .where(n_cls.id.in_(notification_ids))
    )
    for n, a, doc, rname, sname in (await session.execute(ana_stmt)).all():
        if cand := extract_candidate_from_analysis(
            n, a, doc, radar_name=str(rname or ""), source_name=str(sname or "")
        ):
            out.append(cand)
    return out


async def dispatch_webhook_alert_by_notification_id(
    factory: async_sessionmaker[AsyncSession],
    notification_id: UUID,
    *,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
) -> AlertDispatchOutcome:
    """Load one notification and its user's webhook config, then deliver outside DB txn."""
    async with factory() as session:
        notif = await session.get(ent.Notification, notification_id)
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


def _alert_cursor_predicate(cutoff: datetime) -> Any:
    c_at, c_id = UserWebhookConfig.last_alert_cursor_at, UserWebhookConfig.last_alert_cursor_id
    n_at, n_id = ent.Notification.created_at, ent.Notification.id
    return or_(
        and_(c_at.is_(None), n_at >= cutoff),
        and_(c_at.is_not(None), c_id.is_(None), n_at > c_at),
        and_(
            c_at.is_not(None), c_id.is_not(None), or_(n_at > c_at, and_(n_at == c_at, n_id > c_id))
        ),
    )


async def dispatch_recent_notification_alerts(
    factory: async_sessionmaker[AsyncSession],
    *,
    lookback_minutes: int = DEFAULT_ALERT_LOOKBACK_MINUTES,
    batch_size: int = DEFAULT_ALERT_BATCH_SIZE,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
) -> int:
    """Push unread notifications strictly after each user's persistent alert cursor."""
    now_utc = now or datetime.now(UTC)
    cutoff = now_utc - timedelta(minutes=max(1, lookback_minutes))
    n_cls, u_cls = ent.Notification, UserWebhookConfig
    stmt = (
        select(n_cls.id, n_cls.user_id, n_cls.created_at, u_cls)
        .join(u_cls, u_cls.user_id == n_cls.user_id)
        .where(
            u_cls.enabled.is_(True),
            n_cls.status == ent.NotificationStatus.UNREAD,
            _alert_cursor_predicate(cutoff),
        )
        .order_by(n_cls.created_at.asc(), n_cls.id.asc())
        .limit(max(1, batch_size))
    )
    try:
        async with factory() as session:
            rows = list((await session.execute(stmt)).all())
            if not rows:
                return 0
            candidates = await _load_candidates_for_notifications(session, [row[0] for row in rows])
    except Exception:
        _log().warning("webhook_recent_alert_query_failed")
        return 0

    rows.sort(key=lambda row: (_as_utc(row[2]), row[0]))
    by_id = {c.notification_id: c for c in candidates}
    persist, blocked, delivered = _build_status_persister(factory), set(), 0
    for nid, uid, created_at, cfg in rows:
        if uid in blocked:
            continue
        cand = by_id.get(nid)
        if cand is None:
            patch = WebhookStatusPatch(None, False, None, created_at, nid)
            if not await _apply_status(cfg, persist, patch):
                blocked.add(uid)
            continue
        out = await dispatch_alert_for_notification(
            cfg,
            cand,
            sender=sender,
            persist_status=persist,
            now=now_utc,
            alert_cursor=(created_at, nid),
        )
        delivered += int(out.delivered)
        ok = (
            out.delivered or out.skipped_reason == "below_min_score"
        ) and cfg.last_alert_cursor_id == nid
        if not ok:
            blocked.add(uid)
    return delivered


def _digest_time_filter(
    config: WebhookConfigRecord, *, since: datetime | None, default_cutoff: datetime
) -> Any:
    if since is not None:
        return ent.Notification.created_at >= since
    last = _as_utc(config.last_digest_sent_at) if config.last_digest_sent_at is not None else None
    if last is not None and last >= default_cutoff:
        return ent.Notification.created_at > last
    return ent.Notification.created_at >= default_cutoff


async def dispatch_daily_digests(
    factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int = DEFAULT_DIGEST_WINDOW_HOURS,
    max_items_per_user: int = wp.MAX_DIGEST_ITEMS,
    since: datetime | None = None,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
) -> DigestDispatchSummary:
    """Sweep users with enabled daily digests and push bounded bilingual summaries."""
    now_utc = now or datetime.now(UTC)
    default_cutoff = since if since is not None else now_utc - timedelta(hours=max(1, window_hours))
    u_cls, n_cls = UserWebhookConfig, ent.Notification
    cfg_stmt = select(u_cls).where(u_cls.enabled.is_(True), u_cls.daily_digest_enabled.is_(True))
    async with factory() as session:
        configs = list((await session.scalars(cfg_stmt.order_by(u_cls.user_id.asc()))).all())
    if not configs:
        return DigestDispatchSummary()

    persist, sent, skipped, failed = _build_status_persister(factory), 0, 0, 0
    for cfg in configs:
        notif_stmt = (
            select(n_cls.id)
            .where(
                n_cls.user_id == cfg.user_id,
                n_cls.status == ent.NotificationStatus.UNREAD,
                _digest_time_filter(cfg, since=since, default_cutoff=default_cutoff),
            )
            .order_by(n_cls.created_at.desc(), n_cls.id.desc())
            .limit(max(20, max_items_per_user * 4))
        )
        try:
            async with factory() as session:
                ids = list((await session.scalars(notif_stmt)).all())
                cands = await _load_candidates_for_notifications(session, ids)
        except Exception:
            failed += 1
            _log().warning("webhook_digest_query_failed", user_id=str(cfg.user_id))
            continue
        out = await dispatch_digest_for_user(
            cfg,
            cands,
            sender=sender,
            persist_status=persist,
            now=now_utc,
            max_items=max_items_per_user,
        )
        sent += int(out.delivered)
        skipped += int(not out.delivered and out.skipped_reason is not None)
        failed += int(not out.delivered and out.skipped_reason is None)
    return DigestDispatchSummary(len(configs), sent, skipped, failed)
