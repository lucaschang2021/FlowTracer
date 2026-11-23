"""Per-user masked Webhook configuration and test-alert routes."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import User, get_current_user, get_session
from app.schemas.errors import documented_error
from app.schemas.saas import (
    WebhookConfigResponse,
    WebhookConfigUpsertRequest,
    WebhookLanguageLiteral,
    WebhookProviderLiteral,
    WebhookTestResponse,
)
from app.services import saas_webhooks

router = APIRouter(
    responses={
        401: documented_error("Invalid access token"),
        404: documented_error("Webhook configuration not found"),
        422: documented_error("Invalid request"),
    }
)


def _to_config_response(view: saas_webhooks.WebhookConfigView) -> WebhookConfigResponse:
    return WebhookConfigResponse(
        configured=view.configured,
        provider=cast(WebhookProviderLiteral | None, view.provider),
        masked_target=view.masked_target,
        language=cast(WebhookLanguageLiteral, view.language),
        enabled=view.enabled,
        min_score=view.min_score,
        daily_digest_enabled=view.daily_digest_enabled,
        last_sent_at=view.last_sent_at,
        last_error_code=view.last_error_code,
    )


@router.get("/config", response_model=WebhookConfigResponse)
async def get_webhook_config(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> WebhookConfigResponse:
    view = await saas_webhooks.get_webhook_config(session, user_id=user.id)
    return _to_config_response(view)


@router.put("/config", response_model=WebhookConfigResponse)
async def upsert_webhook_config(
    payload: WebhookConfigUpsertRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> WebhookConfigResponse:
    view = await saas_webhooks.upsert_webhook_config(
        session,
        user_id=user.id,
        provider=payload.provider,
        webhook_url=payload.webhook_url,
        language=payload.language,
        enabled=payload.enabled,
        min_score=payload.min_score,
        daily_digest_enabled=payload.daily_digest_enabled,
    )
    return _to_config_response(view)


@router.delete("/config", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook_config(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await saas_webhooks.delete_webhook_config(session, user_id=user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/test", response_model=WebhookTestResponse)
async def test_webhook(
    request: Request,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> WebhookTestResponse:
    sender = getattr(request.app.state, "webhook_alert_sender", None)
    result = await saas_webhooks.send_test_webhook(session, user_id=user.id, sender=sender)
    return WebhookTestResponse(
        delivered=result.delivered,
        provider=cast(WebhookProviderLiteral, result.provider),
        status_code=result.status_code,
        error_code=result.error_code,
    )
