"""Create per-user SaaS webhook notification configuration table.

Revision ID: 20261123_0010
Revises: 20261006_0009

Expand-only table addition for SaaS Web MVP free webhook push configuration.
Downgrade refuses if any user webhook configuration rows exist so user data
cannot be silently dropped.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261123_0010"
down_revision: str | None = "20261006_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_webhook_configs",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("webhook_url", sa.Text(), nullable=False),
        sa.Column("language", sa.String(16), nullable=False, server_default="bilingual"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("min_score", sa.SmallInteger(), nullable=False, server_default=sa.text("75")),
        sa.Column(
            "daily_digest_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
        sa.Column("last_alert_cursor_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_alert_cursor_id", sa.UUID(), nullable=True),
        sa.Column("last_digest_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "provider IN ('feishu', 'dingtalk', 'wecom', 'slack', 'discord', 'generic')",
            name="ck_user_webhook_configs_provider",
        ),
        sa.CheckConstraint(
            "language IN ('zh', 'en', 'bilingual')",
            name="ck_user_webhook_configs_language",
        ),
        sa.CheckConstraint(
            "min_score BETWEEN 0 AND 100",
            name="ck_user_webhook_configs_min_score",
        ),
        sa.CheckConstraint(
            "length(webhook_url) BETWEEN 1 AND 2048",
            name="ck_user_webhook_configs_url_len",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index(
        "ix_user_webhook_configs_enabled_digest",
        "user_webhook_configs",
        ["enabled", "daily_digest_enabled"],
    )


def downgrade() -> None:
    remaining = int(
        op.get_bind().execute(sa.text("SELECT count(*) FROM user_webhook_configs")).scalar() or 0
    )
    if remaining:
        raise RuntimeError(
            "refusing to drop user_webhook_configs: "
            f"{remaining} user webhook configuration row(s) exist"
        )
    op.drop_index("ix_user_webhook_configs_enabled_digest", table_name="user_webhook_configs")
    op.drop_table("user_webhook_configs")
