"""Store event cover and description images in PostgreSQL.

Revision ID: 0010
Revises: 0009
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE event_images (
            id BIGSERIAL PRIMARY KEY,
            event_id BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            mime_type TEXT NOT NULL
                CHECK (mime_type IN ('image/jpeg', 'image/png', 'image/gif', 'image/webp')),
            data BYTEA NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX event_images_event_idx ON event_images (event_id, id)")
    op.execute("ALTER TABLE events ADD COLUMN cover_image_id BIGINT")


def downgrade() -> None:
    op.execute("ALTER TABLE events DROP COLUMN cover_image_id")
    op.execute("DROP TABLE event_images")
