from __future__ import annotations

import asyncio
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.composition import invoke_with_runtime, with_database
from app.core.config import get_settings
from app.services.events import EventPublisher
from app.services.notifications import dispatch_notifications as dispatch_notification_facts
from app.services.webhook_dispatch import (
    dispatch_daily_digests,
    dispatch_recent_notification_alerts,
    dispatch_webhook_alert_by_notification_id,
)
from app.tasks.celery_app import celery_app


async def _dispatch() -> int:
    settings = get_settings()

    async def operation(
        factory: async_sessionmaker[AsyncSession], publisher: EventPublisher
    ) -> int:
        created = await dispatch_notification_facts(factory, publisher)
        await dispatch_recent_notification_alerts(factory)
        return created

    return await invoke_with_runtime(settings, operation)


async def _dispatch_notification_webhook(notification_id: UUID) -> bool:
    settings = get_settings()

    async def operation(factory: async_sessionmaker[AsyncSession]) -> bool:
        outcome = await dispatch_webhook_alert_by_notification_id(factory, notification_id)
        return outcome.delivered

    return await with_database(settings, operation)


async def _dispatch_daily_digests() -> int:
    settings = get_settings()

    async def operation(factory: async_sessionmaker[AsyncSession]) -> int:
        summary = await dispatch_daily_digests(factory)
        return summary.digests_sent

    return await with_database(settings, operation)


@celery_app.task(name="flowtracer.tasks.notifications.dispatch_notifications")  # type: ignore[untyped-decorator]
def dispatch_notifications() -> int:
    return int(asyncio.run(_dispatch()))


@celery_app.task(name="flowtracer.tasks.notifications.dispatch_notification_webhook_alert")  # type: ignore[untyped-decorator]
def dispatch_notification_webhook_alert(notification_id: str) -> bool:
    try:
        parsed_id = UUID(notification_id)
    except ValueError:
        return False
    return bool(asyncio.run(_dispatch_notification_webhook(parsed_id)))


@celery_app.task(name="flowtracer.tasks.notifications.dispatch_daily_webhook_digests")  # type: ignore[untyped-decorator]
def dispatch_daily_webhook_digests() -> int:
    return int(asyncio.run(_dispatch_daily_digests()))
