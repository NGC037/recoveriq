"""Add voice review, PTP rescheduling, and SOS acknowledgement fields.

Revision ID: c19f7c4a8d62
Revises: 7a678a680886
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c19f7c4a8d62"
down_revision: Union[str, Sequence[str], None] = "7a678a680886"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "visit_logs",
        sa.Column("sos_acknowledged_by", sa.String(length=36), nullable=True),
    )
    op.create_foreign_key(
        "fk_visit_logs_sos_acknowledged_by_users",
        "visit_logs",
        "users",
        ["sos_acknowledged_by"],
        ["id"],
    )
    op.add_column(
        "visit_logs",
        sa.Column("sos_acknowledged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "promises_to_pay",
        sa.Column("parent_ptp_id", sa.String(length=36), nullable=True),
    )
    op.create_foreign_key(
        "fk_promises_to_pay_parent_ptp_id",
        "promises_to_pay",
        "promises_to_pay",
        ["parent_ptp_id"],
        ["id"],
    )
    op.create_index(
        "ix_promises_to_pay_parent_ptp_id",
        "promises_to_pay",
        ["parent_ptp_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_promises_to_pay_parent_ptp_id", table_name="promises_to_pay")
    op.drop_constraint(
        "fk_promises_to_pay_parent_ptp_id",
        "promises_to_pay",
        type_="foreignkey",
    )
    op.drop_column("promises_to_pay", "parent_ptp_id")
    op.drop_column("visit_logs", "sos_acknowledged_at")
    op.drop_constraint(
        "fk_visit_logs_sos_acknowledged_by_users",
        "visit_logs",
        type_="foreignkey",
    )
    op.drop_column("visit_logs", "sos_acknowledged_by")
