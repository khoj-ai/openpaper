"""throttle email sign-in codes

Revision ID: 13328fe423e1
Revises: 5b493bf80397
Create Date: 2026-12-06 07:19:56.310719+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "13328fe423e1"
down_revision: Union[str, None] = "5b493bf80397"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "email_signins",
        sa.Column("verify_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "email_signins",
        sa.Column(
            "sent_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.add_column(
        "email_signins",
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.add_column(
        "email_signins",
        sa.Column("sends_in_window", sa.Integer(), server_default="1", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("email_signins", "sends_in_window")
    op.drop_column("email_signins", "window_started_at")
    op.drop_column("email_signins", "sent_at")
    op.drop_column("email_signins", "verify_attempts")
