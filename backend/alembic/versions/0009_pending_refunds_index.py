"""Index payments that need a refund.

The monitoring page shows how many refunds are waiting, every second, on every
API replica; the payments_need_refund alert reads the same set. Partial: only
the rare late payments are in it, so normal payments cost nothing.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-28
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX payments_refund_idx ON payments (updated_at) WHERE needs_refund")


def downgrade() -> None:
    op.execute("DROP INDEX payments_refund_idx")
