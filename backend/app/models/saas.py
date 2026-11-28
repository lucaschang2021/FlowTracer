"""SaaS Web MVP persistence models (webhook configs & alert delivery tracking)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.types import TimestampMixin

WEBHOOK_PROVIDERS: tuple[str, ...] = (
    "feishu",
    "dingtalk",
    "wecom",
    "serverchan",
    "pushplus",
    "slack",
    "discord",
    "generic",
)
WEBHOOK_PROVIDER_SQL = ", ".join(f"'{value}'" for value in WEBHOOK_PROVIDERS)
WEBHOOK_LANGUAGES: tuple[str, ...] = ("zh", "en", "bilingual")
WEBHOOK_LANGUAGE_SQL = ", ".join(f"'{value}'" for value in WEBHOOK_LANGUAGES)
WEBHOOK_DELIVERY_STATUSES: tuple[str, ...] = ("claimed", "delivered", "skipped", "failed")
WEBHOOK_DELIVERY_STATUS_SQL = ", ".join(f"'{value}'" for value in WEBHOOK_DELIVERY_STATUSES)


class UserWebhookConfig(TimestampMixin, Base):
    """Per-user free webhook push target and delivery preferences."""

    __tablename__ = "user_webhook_configs"
    __table_args__ = (
        CheckConstraint(
            f"provider IN ({WEBHOOK_PROVIDER_SQL})",
            name="ck_user_webhook_configs_provider",
        ),
        CheckConstraint(
            f"language IN ({WEBHOOK_LANGUAGE_SQL})",
            name="ck_user_webhook_configs_language",
        ),
        CheckConstraint(
            "min_score BETWEEN 0 AND 100",
            name="ck_user_webhook_configs_min_score",
        ),
        CheckConstraint(
            "length(webhook_url) BETWEEN 1 AND 2048",
            name="ck_user_webhook_configs_url_len",
        ),
        CheckConstraint(
            "consecutive_alert_failures >= 0",
            name="ck_user_webhook_configs_fail_count",
        ),
        Index("ix_user_webhook_configs_enabled_digest", "enabled", "daily_digest_enabled"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    webhook_url: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str] = mapped_column(
        String(16), nullable=False, default="bilingual", server_default="bilingual"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    min_score: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=75, server_default=text("75")
    )
    daily_digest_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_digest_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    alert_window_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    alert_backoff_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    consecutive_alert_failures: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )

    def __repr__(self) -> str:
        return (
            f"UserWebhookConfig(user_id={self.user_id!r}, "
            f"provider={self.provider!r}, enabled={self.enabled!r})"
        )


class WebhookAlertDelivery(TimestampMixin, Base):
    """Per-notification webhook alert delivery state and retry tracking."""

    __tablename__ = "webhook_alert_deliveries"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({WEBHOOK_DELIVERY_STATUS_SQL})",
            name="ck_webhook_alert_deliveries_status",
        ),
        CheckConstraint(
            "attempts >= 0",
            name="ck_webhook_alert_deliveries_attempts",
        ),
        Index(
            "ix_webhook_alert_deliveries_user_status_next",
            "user_id",
            "status",
            "next_attempt_at",
        ),
        Index(
            "ix_webhook_alert_deliveries_status_claimed",
            "status",
            "claimed_at",
        ),
    )

    notification_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notifications.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)

    def __repr__(self) -> str:
        return (
            f"WebhookAlertDelivery(notification_id={self.notification_id!r}, "
            f"status={self.status!r}, attempts={self.attempts!r})"
        )
