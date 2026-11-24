"""SaaS Web MVP persistence models (per-user webhook notification configuration)."""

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
    "slack",
    "discord",
    "generic",
)
WEBHOOK_PROVIDER_SQL = ", ".join(f"'{value}'" for value in WEBHOOK_PROVIDERS)
WEBHOOK_LANGUAGES: tuple[str, ...] = ("zh", "en", "bilingual")
WEBHOOK_LANGUAGE_SQL = ", ".join(f"'{value}'" for value in WEBHOOK_LANGUAGES)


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
    last_alert_cursor_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_alert_cursor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    last_digest_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def __repr__(self) -> str:
        return (
            f"UserWebhookConfig(user_id={self.user_id!r}, "
            f"provider={self.provider!r}, enabled={self.enabled!r})"
        )
