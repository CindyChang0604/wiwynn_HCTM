"""Alert de-duplication.

``dedupe_key`` names one condition (e.g. ``instance_silent:api-1``). The
partial unique index allows at most one OPEN alert per key, so evaluators on
several processes can never open the same alert twice. ``last_seen_at``
drives auto-resolve; ``occurrences`` counts evaluations that saw it.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-27
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE alerts ADD COLUMN dedupe_key TEXT NOT NULL DEFAULT ''")
    op.execute("ALTER TABLE alerts ADD COLUMN last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()")
    op.execute("ALTER TABLE alerts ADD COLUMN occurrences INTEGER NOT NULL DEFAULT 1")
    op.execute(
        "CREATE UNIQUE INDEX alerts_one_open_per_key ON alerts (dedupe_key) "
        "WHERE resolved_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX alerts_one_open_per_key")
    op.execute("ALTER TABLE alerts DROP COLUMN occurrences")
    op.execute("ALTER TABLE alerts DROP COLUMN last_seen_at")
    op.execute("ALTER TABLE alerts DROP COLUMN dedupe_key")
