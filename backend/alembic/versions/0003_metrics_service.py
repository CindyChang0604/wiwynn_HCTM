"""Which kind of process wrote a metrics row.

API replicas and workers both write one row per second; alerts need to tell
"an API replica stopped reporting" from "the worker stopped reporting", and
traffic charts sum only API rows.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-27
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE metrics_per_second ADD COLUMN service TEXT NOT NULL DEFAULT 'api'")


def downgrade() -> None:
    op.execute("ALTER TABLE metrics_per_second DROP COLUMN service")
