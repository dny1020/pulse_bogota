"""Add the ambient noise level of each place (city noise map).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("places", sa.Column("noise_db", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("places", "noise_db")
