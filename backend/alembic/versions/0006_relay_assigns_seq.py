"""The outbox relay assigns seat-change sequence numbers (load test A).

Before: every seat-changing transaction incremented ``events.last_seq``
itself, holding the event row's lock until COMMIT, so all purchases of an
event ran one at a time (LOADTEST.md §8). Now business transactions write
their change with ``seq`` NULL; the single outbox relay numbers committed
changes per event (outbox id order) and only then publishes them.

* ``outbox.seq`` / ``seat_events.seq`` may be NULL until the relay numbers
  the change; ``seat_events.outbox_id`` links history rows to their message.
* Partial indexes find the not-yet-numbered and not-yet-published rows.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE outbox ALTER COLUMN seq DROP NOT NULL")
    op.execute("ALTER TABLE seat_events ALTER COLUMN seq DROP NOT NULL")
    op.execute("ALTER TABLE seat_events ADD COLUMN outbox_id BIGINT")
    op.execute("CREATE INDEX outbox_unnumbered_idx ON outbox (id) WHERE seq IS NULL")
    op.execute(
        "CREATE INDEX outbox_to_publish_idx ON outbox (event_id, seq) "
        "WHERE published_at IS NULL AND seq IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX seat_events_unnumbered_idx ON seat_events (outbox_id) WHERE seq IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX seat_events_unnumbered_idx")
    op.execute("DROP INDEX outbox_to_publish_idx")
    op.execute("DROP INDEX outbox_unnumbered_idx")
    # Changes never numbered cannot be expressed in the old schema.
    op.execute("DELETE FROM seat_events WHERE seq IS NULL")
    op.execute("DELETE FROM outbox WHERE seq IS NULL")
    op.execute("ALTER TABLE seat_events DROP COLUMN outbox_id")
    op.execute("ALTER TABLE seat_events ALTER COLUMN seq SET NOT NULL")
    op.execute("ALTER TABLE outbox ALTER COLUMN seq SET NOT NULL")
