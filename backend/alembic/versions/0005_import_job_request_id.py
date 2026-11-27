"""Seat-import jobs remember the request that created them.

The worker runs the job later, in another process; it adopts this
request_id so the job's log lines are found by the same request_id as the
upload (F6-02).

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE import_jobs ADD COLUMN request_id TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE import_jobs DROP COLUMN request_id")
