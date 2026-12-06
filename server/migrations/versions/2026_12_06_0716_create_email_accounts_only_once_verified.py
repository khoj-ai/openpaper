"""create email accounts only once verified

Pending email sign-ins move to their own table, so an account is only created
once its address is verified.

Revision ID: 5b493bf80397
Revises: 73df7dfe6022
Create Date: 2026-12-06 07:16:28.270674+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b493bf80397"
down_revision: Union[str, None] = "73df7dfe6022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "email_signins",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_email_signins_email"), "email_signins", ["email"], unique=True
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_email_signins_email"), table_name="email_signins")
    op.drop_table("email_signins")
