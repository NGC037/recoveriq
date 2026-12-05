"""add_agent_experience_years

Revision ID: d4a9e3b2c107
Revises: 81c770cd9d59
Create Date: 2026-12-05 13:22:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d4a9e3b2c107"
down_revision: Union[str, Sequence[str], None] = "81c770cd9d59"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("experience_years", sa.Integer(), server_default="0", nullable=False),
    )
    op.alter_column("users", "experience_years", server_default=None)


def downgrade() -> None:
    op.drop_column("users", "experience_years")
