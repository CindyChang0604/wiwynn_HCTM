"""Idempotency record ownership.

An in-progress idempotency record whose request crashed can be taken over by
a retry after ``locked_until``. ``owner_token`` identifies who currently owns
it: the order transaction completes the record only if the token still
matches, so a slow original request and the retry that took over can never
both create an order (DESIGN.md Q3.1).

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-27
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE idempotency_keys ADD COLUMN owner_token TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE idempotency_keys DROP COLUMN owner_token")
