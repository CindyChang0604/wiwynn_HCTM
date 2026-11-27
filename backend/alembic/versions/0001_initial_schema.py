"""Initial schema.

The constraints in this migration are the system's correctness backbone:

* seats_event_position_uq      - a seat position exists once per event (F2-16)
* order_items_active_seat_uq   - a seat belongs to at most one ACTIVE order;
                                 the last line of defence against double
                                 selling (F3-04, DESIGN.md Q1)
* idempotency_keys_user_key_uq - one stored response per (user, key) (DQ-3.1)
* import_jobs_event_sha_uq     - the same file is never imported twice into
                                 the same event (F2-15)
* metrics_per_second PK        - one row per (second, instance) so replicas
                                 never double count (DQ-6.3)

Revision ID: 0001
Revises:
Create Date: 2026-11-27
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


UPGRADE_SQL = """
-- ============ Users & sessions ============
CREATE TABLE users (
    id              BIGSERIAL PRIMARY KEY,
    email           TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    display_name    TEXT NOT NULL DEFAULT '',
    role            TEXT NOT NULL DEFAULT 'user'
                    CHECK (role IN ('admin', 'user', 'viewer')),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    -- Bumped on deactivate / role change: every older token becomes invalid.
    token_version   INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_uq ON users (lower(email));

CREATE TABLE sessions (
    id          UUID PRIMARY KEY,
    user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    revoked_at  TIMESTAMPTZ,
    user_agent  TEXT
);
CREATE INDEX sessions_user_idx ON sessions (user_id);

-- ============ Events, zones, seats ============
CREATE TABLE events (
    id              BIGSERIAL PRIMARY KEY,
    owner_id        BIGINT NOT NULL REFERENCES users(id),
    title           TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    category        TEXT NOT NULL,
    venue           TEXT NOT NULL,
    sale_start_at   TIMESTAMPTZ NOT NULL,
    sale_end_at     TIMESTAMPTZ NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'published')),
    -- Optimistic lock for concurrent edits (If-Match / ETag), F2-05.
    version         INTEGER NOT NULL DEFAULT 1,
    -- Per-event monotonically increasing sequence for real-time push order.
    last_seq        BIGINT NOT NULL DEFAULT 0,
    published_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (sale_end_at > sale_start_at)
);
-- Keyset pagination indexes (sort column + id), F2-02/F2-03.
CREATE INDEX events_created_idx    ON events (created_at, id);
CREATE INDEX events_sale_start_idx ON events (sale_start_at, id);
CREATE INDEX events_title_idx      ON events (title, id);
CREATE INDEX events_owner_idx      ON events (owner_id);
CREATE INDEX events_category_idx   ON events (category);

CREATE TABLE zones (
    id          BIGSERIAL PRIMARY KEY,
    event_id    BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    zone_code   TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    price       INTEGER NOT NULL CHECK (price >= 0),
    CONSTRAINT zones_event_code_uq UNIQUE (event_id, zone_code)
);

CREATE TABLE seats (
    id           BIGSERIAL PRIMARY KEY,
    event_id     BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    zone_id      BIGINT NOT NULL REFERENCES zones(id) ON DELETE CASCADE,
    zone_code    TEXT NOT NULL,
    row_label    TEXT NOT NULL,
    seat_number  INTEGER NOT NULL CHECK (seat_number > 0),
    status       TEXT NOT NULL DEFAULT 'available'
                 CHECK (status IN ('available', 'held', 'sold')),
    order_id     BIGINT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT seats_event_position_uq UNIQUE (event_id, zone_code, row_label, seat_number)
);
-- Allocation by zone picks available seats in a stable order inside the DB.
CREATE INDEX seats_alloc_idx ON seats (event_id, zone_code, status, row_label, seat_number);

-- ============ Orders & payments ============
CREATE TABLE orders (
    id               BIGSERIAL PRIMARY KEY,
    user_id          BIGINT NOT NULL REFERENCES users(id),
    -- RESTRICT: an event with orders cannot be deleted (F2-07).
    event_id         BIGINT NOT NULL REFERENCES events(id) ON DELETE RESTRICT,
    status           TEXT NOT NULL
                     CHECK (status IN ('pending_payment', 'paid', 'cancelled', 'expired')),
    quantity         INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 4),
    subtotal         INTEGER NOT NULL CHECK (subtotal >= 0),
    service_fee      INTEGER NOT NULL CHECK (service_fee >= 0),
    total            INTEGER NOT NULL CHECK (total >= 0),
    hold_expires_at  TIMESTAMPTZ NOT NULL,
    request_id       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at          TIMESTAMPTZ,
    closed_at        TIMESTAMPTZ
);
CREATE INDEX orders_user_event_idx ON orders (user_id, event_id);
CREATE INDEX orders_user_list_idx  ON orders (user_id, created_at, id);
CREATE INDEX orders_event_idx      ON orders (event_id, id);
-- The expiry worker only scans pending orders.
CREATE INDEX orders_pending_expiry_idx ON orders (hold_expires_at)
    WHERE status = 'pending_payment';

CREATE TABLE order_items (
    id          BIGSERIAL PRIMARY KEY,
    order_id    BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    event_id    BIGINT NOT NULL,
    seat_id     BIGINT NOT NULL REFERENCES seats(id),
    zone_code   TEXT NOT NULL,
    unit_price  INTEGER NOT NULL CHECK (unit_price >= 0),
    -- TRUE while the order is pending_payment or paid; set FALSE in the same
    -- transaction that cancels or expires the order.
    is_active   BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE INDEX order_items_order_idx ON order_items (order_id);
-- Last line of defence against selling one seat twice (F3-04).
CREATE UNIQUE INDEX order_items_active_seat_uq ON order_items (seat_id) WHERE is_active;

CREATE TABLE payments (
    id                   BIGSERIAL PRIMARY KEY,
    order_id             BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    provider_payment_id  TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'succeeded', 'failed')),
    amount               INTEGER NOT NULL CHECK (amount >= 0),
    request_id           TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    callback_received_at TIMESTAMPTZ,
    -- A late success callback for an order that already expired.
    needs_refund         BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT payments_provider_id_uq UNIQUE (provider_payment_id)
);
CREATE INDEX payments_order_idx ON payments (order_id);

CREATE TABLE idempotency_keys (
    id               BIGSERIAL PRIMARY KEY,
    user_id          BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key              TEXT NOT NULL,
    request_hash     TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'in_progress'
                     CHECK (status IN ('in_progress', 'completed')),
    response_status  INTEGER,
    response_body    JSONB,
    -- An in_progress record whose owner crashed may be taken over after this.
    locked_until     TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT idempotency_keys_user_key_uq UNIQUE (user_id, key)
);
CREATE INDEX idempotency_keys_created_idx ON idempotency_keys (created_at);

-- ============ Seat import jobs ============
CREATE TABLE import_jobs (
    id              BIGSERIAL PRIMARY KEY,
    event_id        BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    created_by      BIGINT NOT NULL REFERENCES users(id),
    file_sha256     TEXT NOT NULL,
    file_name       TEXT NOT NULL DEFAULT '',
    file_format     TEXT NOT NULL CHECK (file_format IN ('csv', 'json')),
    mode            TEXT NOT NULL DEFAULT 'all_or_nothing'
                    CHECK (mode IN ('all_or_nothing', 'skip_invalid')),
    status          TEXT NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    total_rows      INTEGER,
    processed_rows  INTEGER NOT NULL DEFAULT 0,
    inserted_rows   INTEGER NOT NULL DEFAULT 0,
    error_rows      INTEGER NOT NULL DEFAULT 0,
    error_message   TEXT,
    locked_by       TEXT,
    heartbeat_at    TIMESTAMPTZ,
    attempts        INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at      TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    CONSTRAINT import_jobs_event_sha_uq UNIQUE (event_id, file_sha256)
);
CREATE INDEX import_jobs_queue_idx ON import_jobs (created_at)
    WHERE status IN ('queued', 'running');

-- Raw file kept apart so status polling never loads up to 20 MB.
CREATE TABLE import_files (
    job_id   BIGINT PRIMARY KEY REFERENCES import_jobs(id) ON DELETE CASCADE,
    content  BYTEA NOT NULL
);

CREATE TABLE import_errors (
    id          BIGSERIAL PRIMARY KEY,
    job_id      BIGINT NOT NULL REFERENCES import_jobs(id) ON DELETE CASCADE,
    row_number  INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    raw         TEXT
);
CREATE INDEX import_errors_job_idx ON import_errors (job_id, row_number, id);

-- ============ Real-time: outbox & seat events ============
-- Written in the same transaction as the business change; a relay publishes
-- rows to Redis afterwards, so a crash never loses an event (DESIGN.md Q2/Q4).
CREATE TABLE outbox (
    id            BIGSERIAL PRIMARY KEY,
    event_id      BIGINT NOT NULL,
    seq           BIGINT NOT NULL,
    topic         TEXT NOT NULL,
    payload       JSONB NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at  TIMESTAMPTZ
);
CREATE INDEX outbox_unpublished_idx ON outbox (id) WHERE published_at IS NULL;
CREATE INDEX outbox_event_seq_idx ON outbox (event_id, seq);

CREATE TABLE seat_events (
    id           BIGSERIAL PRIMARY KEY,
    event_id     BIGINT NOT NULL,
    seq          BIGINT NOT NULL,
    seat_id      BIGINT NOT NULL,
    from_status  TEXT,
    to_status    TEXT NOT NULL,
    order_id     BIGINT,
    reason       TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX seat_events_event_seq_idx ON seat_events (event_id, seq);

-- ============ Monitoring ============
CREATE TABLE access_logs (
    id           BIGSERIAL PRIMARY KEY,
    ts           TIMESTAMPTZ NOT NULL,
    request_id   TEXT,
    service      TEXT NOT NULL,
    instance_id  TEXT NOT NULL,
    level        TEXT NOT NULL DEFAULT 'INFO',
    method       TEXT,
    path         TEXT,
    status       INTEGER,
    duration_ms  REAL,
    user_id      BIGINT,
    message      TEXT,
    extra        JSONB
);
CREATE INDEX access_logs_request_idx ON access_logs (request_id);
CREATE INDEX access_logs_ts_idx ON access_logs (ts);

CREATE TABLE metrics_per_second (
    ts               TIMESTAMPTZ NOT NULL,
    instance_id      TEXT NOT NULL,
    requests         INTEGER NOT NULL DEFAULT 0,
    errors_4xx       INTEGER NOT NULL DEFAULT 0,
    errors_5xx       INTEGER NOT NULL DEFAULT 0,
    -- Latency histogram bucket counts, merged across replicas before
    -- computing percentiles (never average per-replica p99).
    latency_hist     JSONB NOT NULL DEFAULT '{}'::jsonb,
    ws_connections   INTEGER NOT NULL DEFAULT 0,
    counters         JSONB NOT NULL DEFAULT '{}'::jsonb,
    db_received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ts, instance_id)
);

CREATE TABLE alerts (
    id          BIGSERIAL PRIMARY KEY,
    rule        TEXT NOT NULL,
    severity    TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    message     TEXT NOT NULL,
    details     JSONB NOT NULL DEFAULT '{}'::jsonb,
    fired_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ,
    acked_at    TIMESTAMPTZ,
    acked_by    BIGINT REFERENCES users(id)
);
CREATE INDEX alerts_fired_idx ON alerts (fired_at DESC);

CREATE TABLE audit_logs (
    id          BIGSERIAL PRIMARY KEY,
    actor_id    BIGINT REFERENCES users(id),
    action      TEXT NOT NULL,
    target      TEXT NOT NULL,
    details     JSONB NOT NULL DEFAULT '{}'::jsonb,
    request_id  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS audit_logs, alerts, metrics_per_second, access_logs,
    seat_events, outbox, import_errors, import_files, import_jobs,
    idempotency_keys, payments, order_items, orders, seats, zones, events,
    sessions, users CASCADE;
"""


def _statements(sql: str) -> list[str]:
    """asyncpg runs one statement per call, so split on statement ends."""
    out = []
    for chunk in sql.split(";\n"):
        code = "\n".join(ln for ln in chunk.splitlines() if not ln.strip().startswith("--"))
        if code.strip():
            out.append(chunk.strip().rstrip(";"))
    return out


def upgrade() -> None:
    for stmt in _statements(UPGRADE_SQL):
        op.execute(stmt)


def downgrade() -> None:
    for stmt in _statements(DOWNGRADE_SQL):
        op.execute(stmt)
