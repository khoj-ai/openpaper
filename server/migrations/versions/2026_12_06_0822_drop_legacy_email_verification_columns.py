"""drop legacy email verification columns

Pending email sign-ins and their codes live in email_signins, so users no
longer holds a verification token.

Revision ID: 27d0da8189a3
Revises: 13328fe423e1
Create Date: 2026-12-06 08:22:04.157861+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "27d0da8189a3"
down_revision: Union[str, None] = "13328fe423e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("users", "email_verification_token")
    op.drop_column("users", "email_verification_expires_at")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "email_verification_expires_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "users", sa.Column("email_verification_token", sa.String(), nullable=True)
    )
