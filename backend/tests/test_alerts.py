"""Alerts: every rule fires on its condition, one alert per condition, no storms,
auto-resolve, pushed to admins live, including the 'all 200 but users are
harmed' cases (F4-03, DQ-6.2)."""

import asyncio
import json

import pytest
from redis.asyncio import Redis
from websockets.asyncio.client import connect

from app.core.config import get_settings
from app.monitoring import alerts
from app.monitoring.alerts import Finding
from tests.wsutil import recv, recv_type, tok


async def put_rows(db, instance="api-1", seconds=range(2, 12), *, requests=0, e5=0, hist=None,
                   counters=None, service="api", lag=1.0, received_ago=0.0):  # fmt: skip
    """Metrics rows for the given seconds ago (ts) as if flushed ``lag`` s later."""
    for n in seconds:
        await db.execute(
            """INSERT INTO metrics_per_second
                 (ts, instance_id, service, requests, errors_5xx, latency_hist, counters,
                  db_received_at)
               VALUES (date_trunc('second', now()) - make_interval(secs => $1), $2, $3, $4, $5,
                       $6::jsonb, $7::jsonb,
                       date_trunc('second', now()) - make_interval(secs => $1)
                         + make_interval(secs => $8) - make_interval(secs => $9))""",
            n, instance, service, requests, e5, json.dumps(hist or {}),
            json.dumps(counters or {}), lag, received_ago,
        )  # fmt: skip


async def round_() -> list[tuple[str, dict]]:
    """One evaluation round (clears the per-interval Redis gate first)."""
    r = Redis.from_url(get_settings().redis_url)
    await r.delete("alerts:eval")
    await r.aclose()
    return await alerts.evaluate_alerts()


def fired(events, rule):
    return [a for e, a in events if e == "fired" and a["rule"] == rule]


# ------------------------------------------------------------------- rules
async def test_5xx_rate_fires_once_and_is_then_just_updated(db):
    await put_rows(db, requests=100, e5=10)  # 10% over 10 s
    events = await round_()
    (a,) = fired(events, "high_5xx_rate")
    assert a["severity"] == "critical" and "10.0%" in a["message"]
    assert fired(await round_(), "high_5xx_rate") == []  # same condition: no new alert
    assert await db.fetchval("SELECT occurrences FROM alerts WHERE rule='high_5xx_rate'") == 2
    assert await db.fetchval("SELECT count(*) FROM alerts") == 1


async def test_overload_503s_are_not_counted_as_faults(db):
    """Shedding load with 503 SERVICE_BUSY means "too many users", not "broken"."""
    await put_rows(db, requests=100, e5=10, counters={"error:SERVICE_BUSY": 10})
    events = await round_()
    (a,) = fired(events, "overloaded")
    assert a["severity"] == "warning" and a["details"]["service_busy"] == 100
    assert fired(events, "high_5xx_rate") == []
    await put_rows(db, instance="api-2", requests=100, e5=20)  # real faults on top: 10%
    assert fired(await round_(), "high_5xx_rate")


async def test_rates_over_too_few_requests_are_ignored(db):
    await put_rows(db, seconds=[3], requests=5, e5=5)  # 100% of 5 requests
    assert fired(await round_(), "high_5xx_rate") == []


async def test_p99_uses_the_merged_histogram(db):
    await put_rows(db, "api-1", seconds=[3], requests=50, hist={"3000": 50})
    await put_rows(db, "api-2", seconds=[3], requests=50, hist={"10": 50})
    (a,) = fired(await round_(), "high_p99")
    assert a["details"]["p99_ms"] > 1000  # half the traffic is slow: p99 is slow


async def test_orders_stopping_while_traffic_continues(db):
    await put_rows(db, seconds=range(40, 320, 10), requests=50,
                   counters={"orders_created": 30})  # baseline ~3/s  # fmt: skip
    await put_rows(db, seconds=range(2, 30), requests=50, counters={"orders_created": 0})
    (a,) = fired(await round_(), "order_rate_drop")
    assert a["details"]["baseline_per_s"] >= 1


async def test_silent_process_and_clock_skew_are_per_instance(db):
    await put_rows(db, "api-1", seconds=[3])  # healthy
    await put_rows(db, "worker-1", seconds=[60], service="worker")  # silent for ~59 s
    # 20 s behind, delivered 3 s ago: well inside the 5 s silence threshold (4 s
    # flaked once the current second's fraction and the round's own time were added)
    await put_rows(db, "api-slow", seconds=[24], lag=21.0)
    events = await round_()
    (silent,) = fired(events, "instance_silent")
    assert silent["dedupe_key"] == "instance_silent:worker-1"
    (skew,) = fired(events, "clock_skew")
    assert skew["dedupe_key"] == "clock_skew:api-slow" and skew["details"]["skew_seconds"] >= 19


async def test_a_gracefully_stopped_process_is_not_reported_silent(db):
    """A deploy or scale-down is not an outage: its last report says "stopped".
    A crash (kill -9) never sends that report and is still caught."""
    await put_rows(db, "api-old", seconds=[61, 60])
    await put_rows(db, "api-old", seconds=[59], counters={"stopped": 1})
    await put_rows(db, "api-crashed", seconds=[61, 60, 59])
    (silent,) = fired(await round_(), "instance_silent")
    assert silent["dedupe_key"] == "instance_silent:api-crashed"


async def test_a_restarted_process_with_the_same_id_is_watched_again(db):
    # docker restart keeps the hostname: an older "stopped" row must not hide
    # a later silence of the restarted process
    await put_rows(db, "api-1", seconds=[90], counters={"stopped": 1})
    await put_rows(db, "api-1", seconds=[60, 59])
    (silent,) = fired(await round_(), "instance_silent")
    assert silent["dedupe_key"] == "instance_silent:api-1"


async def test_outbox_backlog_means_viewers_see_stale_seats(db):
    await db.execute("""INSERT INTO outbox (event_id, seq, topic, payload, created_at)
                        VALUES (1, 1, 'seats', '{}', now() - interval '30 s')""")
    (a,) = fired(await round_(), "outbox_backlog")
    assert a["details"]["oldest_seconds"] >= 29


async def test_a_broken_rule_does_not_silence_the_others(db, monkeypatch):
    async def broken(session):
        raise RuntimeError("bug in a rule")

    monkeypatch.setattr(alerts, "RULES", (broken, *alerts.RULES))
    await put_rows(db, requests=100, e5=50)
    assert fired(await round_(), "high_5xx_rate")


# ----------------------------------------- 'every response is 200' (DQ-6.2)
@pytest.fixture
async def paid_and_waiting(client, db, make_user, login, monkeypatch):
    """A buyer started paying; the provider accepted and never answers."""
    from app.payments import provider
    from tests.ordering import on_sale_event, order

    async def accepted(*a):
        return "http://pay/x"

    async def still_pending(pid):
        return {"payment_id": pid, "status": "pending", "amount": 0}

    monkeypatch.setattr(provider, "create_payment", accepted)
    monkeypatch.setattr(provider, "get_payment", still_pending)
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    h = await login("buyer@x.com")
    o = await order(client, h, event_id, {"seat_ids": seats["A"][:1]})
    p = await client.post(f"/api/v1/orders/{o.json()['id']}/payments", json={}, headers=h)
    assert (o.status_code, p.status_code) == (201, 200)  # the user saw nothing but success
    return o.json()


async def test_payments_stuck_fires_although_nothing_returned_an_error(paid_and_waiting, db):
    from app.payments.reconcile import reconcile_payments

    await db.execute("UPDATE payments SET created_at = now() - interval '2 minutes'")
    assert await reconcile_payments() == {"still_pending": 1}  # reconciliation cannot help
    events = await round_()
    (a,) = fired(events, "payments_stuck")
    assert a["severity"] == "critical" and a["details"]["stuck"] == 1
    assert fired(events, "high_5xx_rate") == []  # the error-rate chart is flat


async def test_expired_holds_not_released_mean_the_worker_is_broken(paid_and_waiting, db):
    from app.orders.service import expire_holds

    await db.execute("UPDATE orders SET hold_expires_at = now() - interval '30 seconds'")
    (a,) = fired(await round_(), "holds_not_released")
    assert a["details"]["overdue"] == 1
    await expire_holds()  # the worker catches up
    await db.execute("UPDATE alerts SET last_seen_at = now() - interval '11 seconds'")
    events = await round_()
    assert [(e, x["rule"]) for e, x in events] == [("resolved", "holds_not_released")]


async def test_payment_failures_alert_once_enough_payments_settled(paid_and_waiting, db):
    """Buyers keep retrying failed payments: every call is a 200, no 5xx."""

    async def settle(status, n):
        await db.execute(
            """INSERT INTO payments (order_id, provider_payment_id, status, amount)
               SELECT order_id, provider_payment_id || '-' || $1 || g, $1, amount
               FROM payments, generate_series(1, $2) g WHERE status = 'pending'""",
            status, n,
        )  # fmt: skip

    await settle("failed", 9)
    assert fired(await round_(), "payment_fail_rate") == []  # 9 settled: too few to judge
    await settle("succeeded", 1)
    events = await round_()
    (a,) = fired(events, "payment_fail_rate")
    assert a["details"] == {"failed": 9, "succeeded": 1}
    assert fired(events, "high_5xx_rate") == []


async def test_a_late_payment_means_a_buyer_paid_without_a_seat(
    paid_and_waiting, db, client, admin
):
    """The hold expired, then the payment succeeded: every response was a 200."""
    await db.execute("UPDATE payments SET status = 'succeeded', needs_refund = true")
    events = await round_()
    (a,) = fired(events, "payments_need_refund")
    assert a["severity"] == "critical" and a["details"] == {"new": 1, "open": 1}
    assert fired(events, "high_5xx_rate") == []
    r = await client.get("/api/v1/admin/metrics", headers=admin)
    assert r.json()["pending_refunds"] == 1  # the monitoring page shows the backlog


# ------------------------------------------------------ dedupe / no storms
async def test_resolves_after_the_condition_is_gone_for_a_while(db):
    await put_rows(db, requests=100, e5=10)
    await round_()
    await db.execute("DELETE FROM metrics_per_second")
    assert await round_() == []  # gone for < 10 s: still open (no flapping on one blip)
    await db.execute("UPDATE alerts SET last_seen_at = now() - interval '11 seconds'")
    (event,) = await round_()
    assert event[0] == "resolved"


async def test_flapping_within_the_cooldown_reopens_silently(db):
    session_findings = [Finding("high_5xx_rate", "critical", "5xx high")]
    from app.core.db import get_sessionmaker

    async def apply(findings):
        async with get_sessionmaker()() as s:
            return await alerts.apply(s, findings)

    assert len(await apply(session_findings)) == 1  # fired
    await db.execute("UPDATE alerts SET last_seen_at = now() - interval '11 seconds'")
    assert [e for e, _ in await apply([])] == ["resolved"]
    assert await apply(session_findings) == []  # back within 60 s: same row, no push
    assert await db.fetchval("SELECT count(*) FROM alerts") == 1
    assert await db.fetchval("SELECT resolved_at IS NULL FROM alerts") is True
    # Resolved long ago: a genuinely new incident gets a new alert.
    await db.execute("UPDATE alerts SET resolved_at = now() - interval '5 minutes'")
    assert [e for e, _ in await apply(session_findings)] == ["fired"]
    assert await db.fetchval("SELECT count(*) FROM alerts") == 2


async def test_concurrent_evaluators_open_one_alert(db):
    from app.core.db import get_sessionmaker

    async def apply():
        async with get_sessionmaker()() as s:
            return await alerts.apply(s, [Finding("payments_stuck", "critical", "stuck")])

    results = await asyncio.gather(*(apply() for _ in range(8)))
    assert sum(len(r) for r in results) == 1
    assert await db.fetchval("SELECT count(*) FROM alerts") == 1


async def test_one_evaluator_per_interval(db):
    await put_rows(db, requests=100, e5=10)
    r = Redis.from_url(get_settings().redis_url)
    await r.delete("alerts:eval")
    await r.aclose()
    results = await asyncio.gather(*(alerts.evaluate_alerts() for _ in range(5)))
    assert sum(1 for x in results if x) == 1


# ------------------------------------------------------------- admin side
@pytest.fixture
async def admin(make_user, login):
    await make_user("admin@x.com", role="admin")
    return await login("admin@x.com")


async def test_admins_list_and_acknowledge_alerts(client, admin, db):
    await put_rows(db, requests=100, e5=10)
    await round_()
    (a,) = (await client.get("/api/v1/admin/alerts", headers=admin)).json()
    r = await client.post(f"/api/v1/admin/alerts/{a['id']}/ack",
                          headers={**admin, "X-Request-ID": "ack-1"})  # fmt: skip
    assert r.status_code == 200 and r.json()["acked_by"] is not None
    again = await client.post(f"/api/v1/admin/alerts/{a['id']}/ack", headers=admin)
    assert again.json()["acked_at"] == r.json()["acked_at"]  # idempotent
    audit = await db.fetch("SELECT action, target, request_id FROM audit_logs")
    assert [tuple(x) for x in audit] == [("alert.ack", f"alert:{a['id']}", "ack-1")]
    assert (await client.post("/api/v1/admin/alerts/999/ack", headers=admin)).status_code == 404
    assert (await client.get("/api/v1/admin/alerts", params={"state": "resolved"},
                             headers=admin)).json() == []  # fmt: skip


async def test_alerts_reach_online_admins_immediately(servers, admin, db):
    (base,) = await servers()
    async with connect(f"{base}/ws/admin/monitor?token={tok(admin)}") as ws:
        assert (await recv(ws))["type"] == "metrics"
        assert await recv_type(ws, "alerts") == {"type": "alerts", "open": []}
        await put_rows(db, requests=100, e5=10)
        await round_()
        msg = await recv_type(ws, "alert", wait_s=3)
    assert msg["event"] == "fired" and msg["alert"]["rule"] == "high_5xx_rate"


async def test_an_api_replica_alerts_when_the_worker_is_dead(servers, admin, db):
    """No test code evaluates here: the replica's own alert loop does."""
    await put_rows(db, "worker-1", seconds=[60], service="worker")
    (base,) = await servers()
    async with connect(f"{base}/ws/admin/monitor?token={tok(admin)}") as ws:
        msg = await recv_type(ws, "alert", wait_s=6)
    assert msg["alert"]["dedupe_key"] == "instance_silent:worker-1"
