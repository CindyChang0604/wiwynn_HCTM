-- Post-load-test consistency check (LT-03).
--
--   docker compose exec -T postgres psql -U hctm -d hctm -v event_id=<id> -v grace=5 \
--       < loadtest/consistency.sql
--
-- Every row is one invariant; `ok` must be true for all of them. Run it after
-- the load has stopped and at least SEAT_HOLD_SECONDS + `grace` seconds have
-- passed, so every abandoned hold has had time to expire.
\set ON_ERROR_STOP on
\pset footer off

CREATE TEMP VIEW lt_checks AS
WITH
ev AS (SELECT id, last_seq FROM events WHERE id = :event_id),
active_items AS (
    SELECT i.seat_id, i.order_id, o.status, o.user_id, o.quantity
    FROM order_items i JOIN orders o ON o.id = i.order_id
    WHERE i.event_id = :event_id AND o.status IN ('pending_payment', 'paid')
),
checks(n, name, expected, actual) AS (
    -- 1. No seat belongs to two live (pending or paid) orders.
    SELECT 1, 'seats held by 2+ live orders', '0',
           (SELECT count(*) FROM (SELECT seat_id FROM active_items
                                  GROUP BY seat_id HAVING count(*) > 1) x)::text
    -- 2. Never more sold than exist.
    UNION ALL
    SELECT 2, 'sold seats <= total seats',
           (SELECT count(*) FROM seats WHERE event_id = :event_id)::text,
           (SELECT count(*) FROM seats WHERE event_id = :event_id AND status = 'sold')::text
    -- 3. Nobody owns more than the per-user limit (4).
    UNION ALL
    SELECT 3, 'buyers over 4 live tickets', '0',
           (SELECT count(*) FROM (SELECT user_id FROM orders
                                  WHERE event_id = :event_id
                                    AND status IN ('pending_payment', 'paid')
                                  GROUP BY user_id HAVING sum(quantity) > 4) x)::text
    -- 4a. Seat status agrees with the order that holds it:
    --     sold <-> in a paid order, held <-> in a pending order, available <-> in none.
    UNION ALL
    SELECT 4, 'seats whose status disagrees with orders', '0',
           (SELECT count(*)
            FROM seats s LEFT JOIN active_items a ON a.seat_id = s.id
            WHERE s.event_id = :event_id
              AND NOT ((s.status = 'sold'      AND a.status = 'paid')
                    OR (s.status = 'held'      AND a.status = 'pending_payment')
                    OR (s.status = 'available' AND a.seat_id IS NULL)))::text
    -- 4b. The seat's order_id pointer agrees too.
    UNION ALL
    SELECT 5, 'seats whose order_id disagrees with orders', '0',
           (SELECT count(*)
            FROM seats s LEFT JOIN active_items a ON a.seat_id = s.id
            WHERE s.event_id = :event_id
              AND s.order_id IS DISTINCT FROM a.order_id)::text
    -- 4c. Every order's item count equals its quantity; closed orders hold nothing.
    UNION ALL
    SELECT 6, 'orders whose items disagree with status/quantity', '0',
           (SELECT count(*) FROM orders o
            WHERE o.event_id = :event_id
              AND (SELECT count(*) FILTER (WHERE i.is_active) FROM order_items i
                   WHERE i.order_id = o.id)
                  <> CASE WHEN o.status IN ('pending_payment', 'paid') THEN o.quantity
                          ELSE 0 END)::text
    -- 5. No hold outlived its expiry (the worker releases them every second).
    UNION ALL
    SELECT 7, 'pending orders past hold_expires_at + grace', '0',
           (SELECT count(*) FROM orders
            WHERE event_id = :event_id AND status = 'pending_payment'
              AND hold_expires_at < now() - make_interval(secs => :grace))::text
    -- 6. Money: every paid order has exactly one successful, non-refunded payment,
    --    and no successful payment is left unaccounted for.
    UNION ALL
    SELECT 8, 'paid orders without exactly 1 successful payment', '0',
           (SELECT count(*) FROM orders o
            WHERE o.event_id = :event_id AND o.status = 'paid'
              AND (SELECT count(*) FROM payments p
                   WHERE p.order_id = o.id AND p.status = 'succeeded'
                     AND NOT p.needs_refund) <> 1)::text
    UNION ALL
    SELECT 9, 'successful payments on unpaid orders, not flagged for refund', '0',
           (SELECT count(*) FROM payments p JOIN orders o ON o.id = p.order_id
            WHERE o.event_id = :event_id AND p.status = 'succeeded'
              AND o.status <> 'paid' AND NOT p.needs_refund)::text
    UNION ALL
    SELECT 10, 'successful (non-refund) payments = paid orders',
           (SELECT count(*) FROM orders WHERE event_id = :event_id AND status = 'paid')::text,
           (SELECT count(*) FROM payments p JOIN orders o ON o.id = p.order_id
            WHERE o.event_id = :event_id AND p.status = 'succeeded'
              AND NOT p.needs_refund)::text
    -- 7. Amounts add up: order totals = item prices + 5 % fee (half up), and
    --    the money collected equals the value of the paid orders.
    UNION ALL
    SELECT 11, 'orders whose amounts do not add up', '0',
           (SELECT count(*) FROM orders o
            JOIN (SELECT order_id, sum(unit_price) AS s FROM order_items
                  WHERE event_id = :event_id GROUP BY order_id) x ON x.order_id = o.id
            WHERE o.subtotal <> x.s
               OR o.service_fee <> floor(x.s * 0.05 + 0.5)
               OR o.total <> o.subtotal + o.service_fee)::text
    UNION ALL
    SELECT 12, 'collected (succeeded payments) = sum of paid order totals',
           (SELECT COALESCE(sum(total), 0) FROM orders
            WHERE event_id = :event_id AND status = 'paid')::text,
           (SELECT COALESCE(sum(p.amount), 0) FROM payments p JOIN orders o ON o.id = p.order_id
            WHERE o.event_id = :event_id AND p.status = 'succeeded'
              AND NOT p.needs_refund)::text
    -- 8. Real-time: the outbox is drained, and the change log has every seq
    --    from 1 to last_seq exactly once (no gaps, no duplicates).
    UNION ALL
    SELECT 13, 'unpublished outbox rows', '0',
           (SELECT count(*) FROM outbox
            WHERE event_id = :event_id AND published_at IS NULL)::text
    UNION ALL
    SELECT 14, 'seat-change seqs present (1..last_seq)',
           (SELECT last_seq FROM ev)::text,
           (SELECT count(DISTINCT seq) FROM seat_events WHERE event_id = :event_id)::text
    UNION ALL
    SELECT 15, 'outbox rows per seq (expect exactly 1 each)',
           (SELECT last_seq FROM ev)::text,
           (SELECT count(*) FROM outbox WHERE event_id = :event_id)::text
)
SELECT n, name, expected, actual,
       CASE WHEN n = 2 THEN actual::bigint <= expected::bigint
            ELSE actual = expected END AS ok
FROM checks;

SELECT n AS "#", name AS "check", expected, actual, ok FROM lt_checks ORDER BY n;
SELECT bool_and(ok) AS all_ok, count(*) FILTER (WHERE NOT ok) AS failed FROM lt_checks \gset
\if :all_ok
\echo 'RESULT: all consistency checks passed'
\else
\echo 'RESULT: ' :failed ' consistency check(s) FAILED'
\endif

-- Context for the report (not pass/fail).
SELECT status, count(*) AS orders, sum(quantity) AS tickets
FROM orders WHERE event_id = :event_id GROUP BY status ORDER BY status;

SELECT status, count(*) AS seats FROM seats WHERE event_id = :event_id
GROUP BY status ORDER BY status;

SELECT p.status, p.needs_refund, count(*) AS payments, sum(p.amount) AS amount
FROM payments p JOIN orders o ON o.id = p.order_id
WHERE o.event_id = :event_id GROUP BY 1, 2 ORDER BY 1, 2;

-- Exit non-zero (psql exit code 3) if any check failed, for scripts and CI.
\if :all_ok
\else
DO $$ BEGIN RAISE EXCEPTION 'consistency check failed'; END $$;
\endif
