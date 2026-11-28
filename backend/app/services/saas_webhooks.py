"""Application service for per-user masked webhook configuration and test delivery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.saas import WEBHOOK_LANGUAGES, WEBHOOK_PROVIDERS, UserWebhookConfig
from app.services.webhook_push import (
    AlertItem,
    WebhookDeliveryResult,
    WebhookError,
    WebhookLanguage,
    WebhookProvider,
    WebhookPushService,
    WebhookTarget,
    validate_webhook_url,
)

_MIN_TAIL_LEN_FOR_SUFFIX = 12


class WebhookAlertSender(Protocol):
    async def __call__(self, target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult: ...


@dataclass(frozen=True, slots=True)
class WebhookConfigView:
    configured: bool
    provider: str | None
    masked_target: str | None
    language: str
    enabled: bool
    min_score: int
    daily_digest_enabled: bool
    last_sent_at: datetime | None
    last_error_code: str | None


@dataclass(frozen=True, slots=True)
class WebhookTestResult:
    delivered: bool
    provider: str
    status_code: int | None
    error_code: str | None


def mask_webhook_url(url: str) -> str:
    """Return an irreversible masked preview like ``https://open.feishu.cn/...abcd``."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "unknown").rstrip(".").lower()
    tail = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    cleaned = tail.rstrip("/")
    if len(cleaned) >= _MIN_TAIL_LEN_FOR_SUFFIX:
        return f"https://{host}/...{cleaned[-4:]}"
    return f"https://{host}/..."


def _view_from_row(row: UserWebhookConfig | None) -> WebhookConfigView:
    if row is None:
        return WebhookConfigView(
            configured=False,
            provider=None,
            masked_target=None,
            language="bilingual",
            enabled=False,
            min_score=75,
            daily_digest_enabled=True,
            last_sent_at=None,
            last_error_code=None,
        )
    return WebhookConfigView(
        configured=True,
        provider=row.provider,
        masked_target=mask_webhook_url(row.webhook_url),
        language=row.language,
        enabled=row.enabled,
        min_score=row.min_score,
        daily_digest_enabled=row.daily_digest_enabled,
        last_sent_at=row.last_sent_at,
        last_error_code=row.last_error_code,
    )


async def _default_alert_sender(target: WebhookTarget, item: AlertItem) -> WebhookDeliveryResult:
    return await WebhookPushService().send_alert(target, item)


def _validate_url_or_raise(url: str) -> None:
    try:
        validate_webhook_url(url)
    except WebhookError as exc:
        raise AppError(status_code=422, code=exc.code, message=exc.safe_message) from None


def _validate_config_fields(*, provider: str, language: str, min_score: int) -> None:
    if provider not in WEBHOOK_PROVIDERS:
        raise AppError(
            status_code=422,
            code="invalid_webhook_provider",
            message="Unsupported webhook provider",
        )
    if language not in WEBHOOK_LANGUAGES:
        raise AppError(
            status_code=422,
            code="invalid_webhook_language",
            message="Unsupported webhook language",
        )
    if not 0 <= min_score <= 100:
        raise AppError(
            status_code=422,
            code="invalid_min_score",
            message="min_score must be between 0 and 100",
        )


def _build_test_alert() -> AlertItem:
    return AlertItem(
        title="FlowTracer 推送通道测试 / FlowTracer Webhook Test Alert",
        source_url="https://flowtracer.example/health",
        score=Decimal("92.00"),
        recommendation="act_now",
        agency_or_source="FlowTracer SaaS Web MVP",
        category="system_test",
        region="global",
        change_indicator="new",
        summary=(
            "FlowTracer 测试推送: 确认您的 Webhook 通道工作正常。"
            " / Test alert from FlowTracer confirming your webhook channel is reachable."
        ),
    )


async def get_webhook_config(
    session: AsyncSession,
    *,
    user_id: UUID,
) -> WebhookConfigView:
    row = await session.scalar(
        select(UserWebhookConfig).where(UserWebhookConfig.user_id == user_id)
    )
    return _view_from_row(row)


async def upsert_webhook_config(
    session: AsyncSession,
    *,
    user_id: UUID,
    provider: str,
    webhook_url: str | None,
    language: str,
    enabled: bool,
    min_score: int,
    daily_digest_enabled: bool,
) -> WebhookConfigView:
    _validate_config_fields(provider=provider, language=language, min_score=min_score)
    row = await session.scalar(
        select(UserWebhookConfig).where(UserWebhookConfig.user_id == user_id)
    )
    if webhook_url is not None:
        _validate_url_or_raise(webhook_url)

    now = datetime.now(UTC)
    if row is None:
        if webhook_url is None:
            raise AppError(
                status_code=422,
                code="webhook_url_required",
                message="Webhook URL is required when creating a webhook configuration",
            )
        row = UserWebhookConfig(
            user_id=user_id,
            provider=provider,
            webhook_url=webhook_url,
            language=language,
            enabled=enabled,
            min_score=min_score,
            daily_digest_enabled=daily_digest_enabled,
            consecutive_alert_failures=0,
        )
        session.add(row)
    else:
        target_changed = row.provider != provider or (
            webhook_url is not None and row.webhook_url != webhook_url
        )
        reenabled = not row.enabled and enabled
        row.provider = provider
        if webhook_url is not None:
            row.webhook_url = webhook_url
        row.language = language
        row.enabled = enabled
        row.min_score = min_score
        row.daily_digest_enabled = daily_digest_enabled
        if target_changed:
            row.last_error_code = None
        if target_changed or reenabled:
            row.alert_backoff_until = None
            row.consecutive_alert_failures = 0
        row.updated_at = now

    await session.commit()
    return _view_from_row(row)


async def delete_webhook_config(session: AsyncSession, *, user_id: UUID) -> None:
    await session.execute(delete(UserWebhookConfig).where(UserWebhookConfig.user_id == user_id))
    await session.commit()


async def send_test_webhook(
    session: AsyncSession,
    *,
    user_id: UUID,
    sender: WebhookAlertSender | None = None,
) -> WebhookTestResult:
    row = await session.scalar(
        select(UserWebhookConfig).where(UserWebhookConfig.user_id == user_id)
    )
    if row is None:
        raise AppError(
            status_code=404,
            code="webhook_not_configured",
            message="Webhook configuration not found",
        )

    _validate_url_or_raise(row.webhook_url)
    target = WebhookTarget(
        provider=WebhookProvider(row.provider),
        url=row.webhook_url,
        language=cast(WebhookLanguage, row.language),
    )
    active_sender = sender or _default_alert_sender
    now = datetime.now(UTC)
    try:
        delivery = await active_sender(target, _build_test_alert())
    except WebhookError as exc:
        safe_code = exc.code[:80]
        row.last_error_code = safe_code
        row.updated_at = now
        await session.commit()
        return WebhookTestResult(
            delivered=False,
            provider=row.provider,
            status_code=exc.status_code,
            error_code=safe_code,
        )

    if delivery.delivered:
        row.last_sent_at = now
        row.last_error_code = None
        row.alert_backoff_until = None
        row.consecutive_alert_failures = 0
    else:
        row.last_error_code = (delivery.error_code or "delivery_failed")[:80]
    row.updated_at = now
    await session.commit()
    return WebhookTestResult(
        delivered=delivery.delivered,
        provider=row.provider,
        status_code=delivery.status_code,
        error_code=delivery.error_code,
    )
