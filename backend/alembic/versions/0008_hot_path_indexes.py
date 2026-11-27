"""Index two hot lookups that scanned whole tables under load.

* seats(order_id): marking an order's seats sold (payment callback) and
  releasing them (cancel, hold expiry) look seats up by order_id, which had
  no index. Every paid order read the whole seats table (1.28 M rows on the
  test machine, most of them from the report benchmark). pg_stat_statements
  showed this one statement using 94 % of all database time in load test A
  (LOADTEST.md §8.8). Partial: only seats that belong to an order are
  indexed, so the many available seats cost nothing.
* metrics_per_second(db_received_at): "which processes are alive" (the
  monitoring page every second, the instance_silent alert every 2 s) filtered
  on it without an index: 9,930 full scans, 257 million rows read.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-28
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX seats_order_idx ON seats (order_id) WHERE order_id IS NOT NULL")
    op.execute("CREATE INDEX metrics_received_idx ON metrics_per_second (db_received_at)")


def downgrade() -> None:
    op.execute("DROP INDEX metrics_received_idx")
    op.execute("DROP INDEX seats_order_idx")
