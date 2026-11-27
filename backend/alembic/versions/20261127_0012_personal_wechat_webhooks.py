"""Allow personal WeChat webhook providers (ServerChan & PushPlus).

Revision ID: 20261127_0012
Revises: 20261125_0011

Expand-only CHECK constraint update on ``user_webhook_configs.provider`` adding
``serverchan`` and ``pushplus``. Downgrade refuses if any rows use those providers.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261127_0012"
down_revision: str | None = "20261125_0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_CHECK = "provider IN ('feishu', 'dingtalk', 'wecom', 'slack', 'discord', 'generic')"
_NEW_CHECK = (
    "provider IN ('feishu', 'dingtalk', 'wecom', 'serverchan', "
    "'pushplus', 'slack', 'discord', 'generic')"
)


def upgrade() -> None:
    op.drop_constraint(
        "ck_user_webhook_configs_provider",
        "user_webhook_configs",
        type_="check",
    )
    op.create_check_constraint(
        "ck_user_webhook_configs_provider",
        "user_webhook_configs",
        _NEW_CHECK,
    )


def downgrade() -> None:
    remaining = int(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM user_webhook_configs "
                "WHERE provider IN ('serverchan', 'pushplus')"
            )
        )
        .scalar()
        or 0
    )
    if remaining:
        raise RuntimeError(
            "refusing to narrow user_webhook_configs.provider: "
            f"{remaining} personal WeChat webhook configuration row(s) exist"
        )
    op.drop_constraint(
        "ck_user_webhook_configs_provider",
        "user_webhook_configs",
        type_="check",
    )
    op.create_check_constraint(
        "ck_user_webhook_configs_provider",
        "user_webhook_configs",
        _OLD_CHECK,
    )
