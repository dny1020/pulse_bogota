"""Add raw bus signals (median speed + bus count) captured per scoring run.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("history", sa.Column("bus_speed_kmh", sa.Float(), nullable=True))
    op.add_column("history", sa.Column("bus_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("history", "bus_count")
    op.drop_column("history", "bus_speed_kmh")
