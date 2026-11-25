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
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import entities as ent
from app.models.opportunity import OpportunityItem, OpportunityScore
from app.models.saas import UserWebhookConfig
from app.services import webhook_delivery_store as store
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
    digest_sent_at: datetime | None = None

    def to_values(self) -> dict[str, Any]:
        vals: dict[str, Any] = {}
        if self.sent_at is not None:
            vals["last_sent_at"] = self.sent_at
        if self.clear_error or self.error_code is not None:
            vals["last_error_code"] = None if self.clear_error else self.error_code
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
        due_val = float("inf") if d is None else d
        return (
            -c.item.score,
            int(d is None),
            due_val,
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
        extract_change_indicator(m, title=item.title, reason=s),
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
    ai = wp.AlertItem(
        t,
        notif.url or doc.canonical_url,
        analysis.radar_score,
        rec,
        source_name or radar_name,
        analysis.category or "",
        change_indicator=extract_change_indicator(None, title=t, reason=s),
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


async def _send_webhook_operation(
    config: WebhookConfigRecord,
    send_op: Callable[[wp.WebhookTarget], Awaitable[wp.WebhookDeliveryResult]],
    *,
    kind: str,
    extra_log: Mapping[str, Any],
    persist: StatusUpdater | None = None,
    success_patch: WebhookStatusPatch | None = None,
) -> AlertDispatchOutcome:
    """Invoke a webhook transport safely (fail-closed on exceptions or ``delivered=False``)."""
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
        if success_patch is not None:
            await _apply_status(config, persist, WebhookStatusPatch(error_code=code))
        log.warning(
            f"webhook_{kind}_dispatch_failed", user_id=uid, error_code=code, **extra, **extra_log
        )
        return AlertDispatchOutcome(False, status_code=sc, error_code=code)
    if success_patch is not None:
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
) -> AlertDispatchOutcome:
    """Gate, format, and dispatch one webhook alert without raising or rolling back facts."""
    if not config.enabled:
        return AlertDispatchOutcome(False, skipped_reason="disabled")
    if candidate.item.score < Decimal(config.min_score):
        return AlertDispatchOutcome(False, skipped_reason="below_min_score")
    active: WebhookSender = sender if sender is not None else wp.WebhookPushService()
    patch = WebhookStatusPatch(sent_at=now or datetime.now(UTC), clear_error=True)
    return await _send_webhook_operation(
        config,
        lambda t: active.send_alert(t, candidate.item),
        kind="alert",
        extra_log={"notification_id": str(candidate.notification_id)},
        persist=persist_status,
        success_patch=patch,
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
    return await _send_webhook_operation(
        config,
        lambda t: active.send_daily_digest(t, digest),
        kind="digest",
        extra_log={"item_count": len(digest.items)},
        persist=persist_status,
        success_patch=patch,
    )


def _build_status_persister(factory: async_sessionmaker[AsyncSession]) -> StatusUpdater:
    async def _persist(user_id: UUID, patch: WebhookStatusPatch) -> None:
        await store.persist_config_status_values(factory, user_id=user_id, values=patch.to_values())

    return _persist


async def _load_candidates_for_notifications(
    session: AsyncSession, notification_ids: Sequence[UUID]
) -> list[AlertCandidate]:
    opp_rows, ana_rows = await store.load_notification_join_rows(session, notification_ids)
    out: list[AlertCandidate] = []
    for n, s, item, rname in opp_rows:
        if cand := extract_candidate_from_opportunity(n, s, item, radar_name=str(rname or "")):
            out.append(cand)
    for n, a, doc, rname, sname in ana_rows:
        if cand := extract_candidate_from_analysis(
            n, a, doc, radar_name=str(rname or ""), source_name=str(sname or "")
        ):
            out.append(cand)
    return out


async def _deliver_claimed_alert(
    factory: async_sessionmaker[AsyncSession],
    config: WebhookConfigRecord,
    nid: UUID,
    cand: AlertCandidate | None,
    *,
    sender: WebhookSender | None,
    now_utc: datetime,
    anchor_at: datetime | None,
    backoff: tuple[int, int],
) -> AlertDispatchOutcome:
    uid, base_s, max_s = config.user_id, backoff[0], backoff[1]
    if cand is None or cand.item.score < Decimal(config.min_score):
        await store.mark_delivery_skipped(
            factory, notification_id=nid, user_id=uid, now_utc=now_utc, anchor_at=anchor_at
        )
        return AlertDispatchOutcome(
            False, skipped_reason="not_found" if cand is None else "below_min_score"
        )
    active: WebhookSender = sender if sender is not None else wp.WebhookPushService()
    out = await _send_webhook_operation(
        config,
        lambda t: active.send_alert(t, cand.item),
        kind="alert",
        extra_log={"notification_id": str(nid)},
    )
    if out.delivered:
        await store.mark_delivery_succeeded(
            factory, notification_id=nid, user_id=uid, now_utc=now_utc, anchor_at=anchor_at
        )
        return out
    err = out.error_code or "webhook_dispatch_error"
    await store.mark_delivery_failed(
        factory,
        notification_id=nid,
        user_id=uid,
        error_code=err,
        now_utc=now_utc,
        anchor_at=anchor_at,
        base_backoff_seconds=base_s,
        max_backoff_seconds=max_s,
    )
    return out


async def dispatch_webhook_alert_by_notification_id(
    factory: async_sessionmaker[AsyncSession],
    notification_id: UUID,
    *,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
    base_backoff_seconds: int = store.DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = store.DEFAULT_MAX_BACKOFF_SECONDS,
    stale_claim_seconds: int = store.DEFAULT_STALE_CLAIM_SECONDS,
) -> AlertDispatchOutcome:
    """Load, atomically claim, and deliver one notification alert outside DB transactions."""
    now_utc = now or datetime.now(UTC)
    async with factory() as session:
        notif = await session.get(ent.Notification, notification_id)
        if notif is None:
            return AlertDispatchOutcome(False, skipped_reason="not_found")
        cfg = await session.get(UserWebhookConfig, notif.user_id)
        if cfg is None:
            return AlertDispatchOutcome(False, skipped_reason="not_configured")
        cands = await _load_candidates_for_notifications(session, [notif.id])
    if not cands:
        return AlertDispatchOutcome(False, skipped_reason="not_found")
    if not cfg.enabled:
        return AlertDispatchOutcome(False, skipped_reason="disabled")
    claimed = await store.claim_alert_delivery(
        factory,
        notification_id=notif.id,
        user_id=notif.user_id,
        now_utc=now_utc,
        stale_claim_seconds=stale_claim_seconds,
    )
    if not claimed:
        return AlertDispatchOutcome(False, skipped_reason="already_claimed")
    return await _deliver_claimed_alert(
        factory,
        cfg,
        notif.id,
        cands[0],
        sender=sender,
        now_utc=now_utc,
        anchor_at=None,
        backoff=(base_backoff_seconds, max_backoff_seconds),
    )


async def dispatch_recent_notification_alerts(
    factory: async_sessionmaker[AsyncSession],
    *,
    lookback_minutes: int = DEFAULT_ALERT_LOOKBACK_MINUTES,
    batch_size: int = DEFAULT_ALERT_BATCH_SIZE,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
    base_backoff_seconds: int = store.DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = store.DEFAULT_MAX_BACKOFF_SECONDS,
    stale_claim_seconds: int = store.DEFAULT_STALE_CLAIM_SECONDS,
) -> int:
    """Push due unread alerts in fair per-user round-robin order with atomic ledger claims."""
    now_utc = now or datetime.now(UTC)
    cutoff = now_utc - timedelta(minutes=max(1, lookback_minutes))
    try:
        async with factory() as session:
            rows = await store.select_due_alert_rows(
                session,
                now_utc=now_utc,
                cutoff=cutoff,
                batch_size=batch_size,
                stale_claim_seconds=stale_claim_seconds,
            )
            if not rows:
                return 0
            cands = await _load_candidates_for_notifications(
                session, [r.notification_id for r in rows]
            )
    except Exception:
        _log().warning("webhook_recent_alert_query_failed")
        return 0

    by_id, backed_off, delivered = {c.notification_id: c for c in cands}, set(), 0
    backoff = (base_backoff_seconds, max_backoff_seconds)
    for row in rows:
        if row.user_id in backed_off or not row.config.enabled:
            continue
        if not await store.claim_alert_delivery(
            factory,
            notification_id=row.notification_id,
            user_id=row.user_id,
            now_utc=now_utc,
            stale_claim_seconds=stale_claim_seconds,
        ):
            continue
        out = await _deliver_claimed_alert(
            factory,
            row.config,
            row.notification_id,
            by_id.get(row.notification_id),
            sender=sender,
            now_utc=now_utc,
            anchor_at=cutoff,
            backoff=backoff,
        )
        if out.delivered:
            delivered += 1
        elif out.skipped_reason is None:
            backed_off.add(row.user_id)
    return delivered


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
    async with factory() as session:
        configs = await store.select_enabled_digest_configs(session)
    if not configs:
        return DigestDispatchSummary()
    persist, sent, skipped, failed = _build_status_persister(factory), 0, 0, 0
    lim = max(20, max_items_per_user * 4)
    for cfg in configs:
        try:
            async with factory() as session:
                ids = await store.select_digest_notification_ids(
                    session,
                    user_id=cfg.user_id,
                    last_digest_sent_at=cfg.last_digest_sent_at,
                    since=since,
                    default_cutoff=default_cutoff,
                    limit=lim,
                )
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
