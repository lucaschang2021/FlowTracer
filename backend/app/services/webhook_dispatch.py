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
    if not (url := (config.webhook_url or "").strip()):
        raise wp.WebhookError("invalid_webhook_url", "Webhook URL is empty", retryable=False)
    return wp.WebhookTarget(provider, url, normalize_language(config.language))


def _log() -> Any:
    return structlog.get_logger("app.services.webhook_dispatch")


def extract_change_indicator(
    metadata: Mapping[str, Any] | None, *, title: str = "", reason: str = ""
) -> str | None:
    """Derive a concise change indicator from metadata flags or notice wording."""
    if isinstance(metadata, Mapping):
        if isinstance(exp := metadata.get("change_indicator"), str) and exp.strip():
            return exp.strip()[:48]
        for ks, lbl in _META_CHANGE_RULES:
            if any(metadata.get(k) is True for k in ks):
                return lbl
    hay = f"{title} {reason}".casefold()
    return next((lbl for hs, lbl in _TEXT_CHANGE_RULES if any(t in hay for t in hs)), None)


def alert_item_from_candidate(candidate: AlertCandidate) -> wp.AlertItem:
    return candidate.item


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _make_tick(
    now: datetime | None, clock: Callable[[], datetime] | None
) -> Callable[[], datetime]:
    def _next() -> datetime:
        if clock is not None:
            return _as_utc(clock())
        return _as_utc(now) if now else datetime.now(UTC)

    return _next


def sort_digest_candidates(
    candidates: Sequence[AlertCandidate], *, limit: int = wp.MAX_DIGEST_ITEMS
) -> tuple[AlertCandidate, ...]:
    """Sort candidates by score DESC, soonest deadline ASC, newest created_at DESC."""

    def _key(c: AlertCandidate) -> tuple[Decimal, int, float, float, str]:
        d = _as_utc(c.item.deadline).timestamp() if isinstance(c.item.deadline, datetime) else None
        cr = _as_utc(c.created_at).timestamp() if isinstance(c.created_at, datetime) else 0.0
        return (
            -c.item.score,
            int(d is None),
            float("inf") if d is None else d,
            -cr,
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
    chg = extract_change_indicator(None, title=t, reason=s)
    url = notif.url or doc.canonical_url
    ai = wp.AlertItem(
        t,
        url,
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
    if not (values := patch.to_values()):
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
            err_msg = "Webhook delivery returned delivered=False"
            raise wp.WebhookError(
                "webhook_delivery_failed", err_msg, retryable=True, status_code=res.status_code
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
    if not config.enabled or candidate.item.score < Decimal(config.min_score):
        skip = "disabled" if not config.enabled else "below_min_score"
        return AlertDispatchOutcome(False, skipped_reason=skip)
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
    qualifying = [c for c in candidates if c.item.score >= Decimal(config.min_score)]
    if not config.enabled or not config.daily_digest_enabled or not qualifying:
        skip = "no_items" if (config.enabled and config.daily_digest_enabled) else "disabled"
        return AlertDispatchOutcome(False, skipped_reason=skip)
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


async def _load_candidates_for_notifications(
    session: AsyncSession, notification_ids: Sequence[UUID]
) -> list[AlertCandidate]:
    opp_rows, ana_rows = await store.load_notification_join_rows(session, notification_ids)
    out: list[AlertCandidate] = []
    for n, s, i, r in opp_rows:
        if c := extract_candidate_from_opportunity(n, s, i, radar_name=str(r or "")):
            out.append(c)
    for n, a, d, r, s in ana_rows:
        if c := extract_candidate_from_analysis(
            n, a, d, radar_name=str(r or ""), source_name=str(s or "")
        ):
            out.append(c)
    return out


async def _deliver_claimed_alert(
    factory: async_sessionmaker[AsyncSession],
    claim: store.ClaimedDelivery,
    cand: AlertCandidate | None,
    *,
    sender: WebhookSender | None,
    tick: Callable[[], datetime],
    anchor_at: datetime | None,
    backoff: tuple[int, int],
) -> tuple[AlertDispatchOutcome, bool]:
    cfg = claim.config
    if cand is None or cand.item.score < Decimal(cfg.min_score):
        await store.mark_delivery_skipped(factory, claim=claim, now_utc=tick(), anchor_at=anchor_at)
        skip = "not_found" if cand is None else "below_min_score"
        return AlertDispatchOutcome(False, skipped_reason=skip), False
    active: WebhookSender = sender if sender is not None else wp.WebhookPushService()
    out = await _send_webhook_operation(
        cfg,
        lambda t: active.send_alert(t, cand.item),
        kind="alert",
        extra_log={"notification_id": str(claim.notification_id)},
    )
    finish_now = tick()
    if out.delivered:
        ok = await store.mark_delivery_succeeded(
            factory, claim=claim, now_utc=finish_now, anchor_at=anchor_at
        )
        return (out if ok else AlertDispatchOutcome(False, skipped_reason="stale_claim")), False
    backed = await store.mark_delivery_failed(
        factory,
        claim=claim,
        error_code=out.error_code or "webhook_dispatch_error",
        now_utc=finish_now,
        anchor_at=anchor_at,
        base_backoff_seconds=backoff[0],
        max_backoff_seconds=backoff[1],
    )
    return out, backed is not None


async def dispatch_webhook_alert_by_notification_id(
    factory: async_sessionmaker[AsyncSession],
    notification_id: UUID,
    *,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    base_backoff_seconds: int = store.DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = store.DEFAULT_MAX_BACKOFF_SECONDS,
    stale_claim_seconds: int = store.DEFAULT_STALE_CLAIM_SECONDS,
) -> AlertDispatchOutcome:
    """Load, atomically claim with fresh config, and deliver one alert outside DB transactions."""
    tick = _make_tick(now, clock)
    async with factory() as session:
        if (notif := await session.get(ent.Notification, notification_id)) is None:
            return AlertDispatchOutcome(False, skipped_reason="not_found")
        if (cfg := await session.get(UserWebhookConfig, notif.user_id)) is None:
            return AlertDispatchOutcome(False, skipped_reason="not_configured")
        cands = await _load_candidates_for_notifications(session, [notif.id])
    if not cands or not cfg.enabled:
        return AlertDispatchOutcome(False, skipped_reason="not_found" if not cands else "disabled")
    claim = await store.claim_alert_delivery(
        factory,
        notification_id=notif.id,
        user_id=notif.user_id,
        now_utc=tick(),
        stale_claim_seconds=stale_claim_seconds,
        enforce_user_backoff=False,
    )
    if claim is None:
        return AlertDispatchOutcome(False, skipped_reason="already_claimed")
    out, _ = await _deliver_claimed_alert(
        factory,
        claim,
        cands[0],
        sender=sender,
        tick=tick,
        anchor_at=None,
        backoff=(base_backoff_seconds, max_backoff_seconds),
    )
    return out


async def dispatch_recent_notification_alerts(
    factory: async_sessionmaker[AsyncSession],
    *,
    lookback_minutes: int = DEFAULT_ALERT_LOOKBACK_MINUTES,
    batch_size: int = DEFAULT_ALERT_BATCH_SIZE,
    sender: WebhookSender | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    base_backoff_seconds: int = store.DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = store.DEFAULT_MAX_BACKOFF_SECONDS,
    stale_claim_seconds: int = store.DEFAULT_STALE_CLAIM_SECONDS,
) -> int:
    """Push due unread alerts in fair round-robin order with per-claim clocks & config fencing."""
    tick = _make_tick(now, clock)
    select_now = tick()
    cutoff = select_now - timedelta(minutes=max(1, lookback_minutes))
    anchor_at = cutoff - timedelta(microseconds=1)
    try:
        async with factory() as session:
            rows = await store.select_due_alert_rows(
                session,
                now_utc=select_now,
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
        if row.user_id in backed_off:
            continue
        claim = await store.claim_alert_delivery(
            factory,
            notification_id=row.notification_id,
            user_id=row.user_id,
            now_utc=tick(),
            stale_claim_seconds=stale_claim_seconds,
        )
        if claim is None:
            continue
        out, should_backoff = await _deliver_claimed_alert(
            factory,
            claim,
            by_id.get(row.notification_id),
            sender=sender,
            tick=tick,
            anchor_at=anchor_at,
            backoff=backoff,
        )
        if out.delivered:
            delivered += 1
        elif should_backoff:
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
    clock: Callable[[], datetime] | None = None,
) -> DigestDispatchSummary:
    """Sweep users with enabled daily digests using fresh per-user config & fenced writeback."""
    tick = _make_tick(now, clock)
    default_cutoff = _as_utc(since) if since else tick() - timedelta(hours=max(1, window_hours))
    async with factory() as session:
        configs = await store.select_enabled_digest_configs(session)
    if not configs:
        return DigestDispatchSummary()
    sent, skipped, failed, lim = 0, 0, 0, max(20, max_items_per_user * 4)
    for cfg in configs:
        try:
            async with factory() as session:
                if (loaded := await store.load_fresh_digest_config(session, cfg.user_id)) is None:
                    skipped += 1
                    continue
                fresh_cfg, provider, webhook_url = loaded
                ids = await store.select_digest_notification_ids(
                    session,
                    user_id=fresh_cfg.user_id,
                    last_digest_sent_at=fresh_cfg.last_digest_sent_at,
                    since=since,
                    default_cutoff=default_cutoff,
                    limit=lim,
                )
                cands = await _load_candidates_for_notifications(session, ids)
        except Exception:
            failed += 1
            _log().warning("webhook_digest_query_failed", user_id=str(cfg.user_id))
            continue

        async def _persist(
            uid: UUID, patch: WebhookStatusPatch, p: str = provider, u: str = webhook_url
        ) -> None:
            await store.persist_config_status_values(
                factory,
                user_id=uid,
                values=patch.to_values(),
                expected_provider=p,
                expected_webhook_url=u,
                require_enabled=True,
                require_digest_enabled=True,
            )

        out = await dispatch_digest_for_user(
            fresh_cfg,
            cands,
            sender=sender,
            persist_status=_persist,
            now=tick(),
            max_items=max_items_per_user,
        )
        sent += int(out.delivered)
        skipped += int(not out.delivered and out.skipped_reason is not None)
        failed += int(not out.delivered and out.skipped_reason is None)
    return DigestDispatchSummary(len(configs), sent, skipped, failed)
