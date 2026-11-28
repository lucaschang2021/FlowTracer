"""Add per-notification webhook alert delivery tracking and backoff state.

Revision ID: 20261125_0011
Revises: 20261123_0010

Successor migration to published 20261123_0010 so existing databases at 0010
upgrade cleanly without mutating historical migration state. Adds per-user
digest/window/backoff columns on ``user_webhook_configs`` and creates
``webhook_alert_deliveries`` for identity-based delivery tracking.

Upgrade cutover rule (0010 -> 0011):
- Existing configs with ``last_sent_at IS NOT NULL`` backfill
  ``alert_window_started_at = last_sent_at`` so already-sent unread alerts
  (``created_at <= last_sent_at``) are never replayed when the per-notification
  delivery ledger starts empty, while unsent unread alerts and new post-upgrade
  notifications (``created_at > last_sent_at``) are delivered normally.
- Configs with ``last_sent_at IS NULL`` keep ``alert_window_started_at = NULL``
  and use the initial lookback window until anchored on first alert dispatch.

Downgrade refuses if any delivery tracking rows exist.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261125_0011"
down_revision: str | None = "20261123_0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_webhook_configs",
        sa.Column("last_digest_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "user_webhook_configs",
        sa.Column("alert_window_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE user_webhook_configs "
            "SET alert_window_started_at = last_sent_at "
            "WHERE last_sent_at IS NOT NULL AND alert_window_started_at IS NULL"
        )
    )
    op.add_column(
        "user_webhook_configs",
        sa.Column("alert_backoff_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "user_webhook_configs",
        sa.Column(
            "consecutive_alert_failures",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_user_webhook_configs_fail_count",
        "user_webhook_configs",
        "consecutive_alert_failures >= 0",
    )

    op.create_table(
        "webhook_alert_deliveries",
        sa.Column("notification_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column(
            "attempts",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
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
            "status IN ('claimed', 'delivered', 'skipped', 'failed')",
            name="ck_webhook_alert_deliveries_status",
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="ck_webhook_alert_deliveries_attempts",
        ),
        sa.ForeignKeyConstraint(["notification_id"], ["notifications.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("notification_id"),
    )
    op.create_index(
        "ix_webhook_alert_deliveries_user_status_next",
        "webhook_alert_deliveries",
        ["user_id", "status", "next_attempt_at"],
    )
    op.create_index(
        "ix_webhook_alert_deliveries_status_claimed",
        "webhook_alert_deliveries",
        ["status", "claimed_at"],
    )


def downgrade() -> None:
    remaining = int(
        op.get_bind().execute(sa.text("SELECT count(*) FROM webhook_alert_deliveries")).scalar()
        or 0
    )
    if remaining:
        raise RuntimeError(
            "refusing to drop webhook_alert_deliveries: "
            f"{remaining} webhook alert delivery row(s) exist"
        )
    op.drop_index(
        "ix_webhook_alert_deliveries_status_claimed",
        table_name="webhook_alert_deliveries",
    )
    op.drop_index(
        "ix_webhook_alert_deliveries_user_status_next",
        table_name="webhook_alert_deliveries",
    )
    op.drop_table("webhook_alert_deliveries")
    op.drop_constraint(
        "ck_user_webhook_configs_fail_count",
        "user_webhook_configs",
        type_="check",
    )
    op.drop_column("user_webhook_configs", "consecutive_alert_failures")
    op.drop_column("user_webhook_configs", "alert_backoff_until")
    op.drop_column("user_webhook_configs", "alert_window_started_at")
    op.drop_column("user_webhook_configs", "last_digest_sent_at")
