"""Index the foreign keys that lacked one: order_items(seat_id), seats(zone_id).

Deleting a seat makes PostgreSQL check that no order line references it.
The only index on order_items.seat_id was the partial unique index
``WHERE is_active``, which that check cannot use, so every deleted seat
scanned the whole order_items table. Found when the load-test cleanup hung:
removing two 10,000-seat events next to 1.25 M order lines took longer than
the run itself (LOADTEST.md §8.6). Deleting an event (F2-06) or re-importing
seats hit the same scan.

seats(zone_id) is the same pattern one level up: deleting an event cascades
to its zones, and each deleted zone scanned the whole seats table for its
seats. tests/test_schema_constraints.py now fails for any foreign key
without a usable index.

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-28
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX order_items_seat_idx ON order_items (seat_id)")
    op.execute("CREATE INDEX seats_zone_idx ON seats (zone_id)")


def downgrade() -> None:
    op.execute("DROP INDEX seats_zone_idx")
    op.execute("DROP INDEX order_items_seat_idx")
