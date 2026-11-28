"""Alerts: custom rules over metrics and business state (F4-03, DQ-6.2).

Evaluated every ``ALERT_EVAL_INTERVAL_SECONDS`` by whichever process wins the
round: the worker AND every API replica try, a Redis ``SET NX`` (plus a
PostgreSQL advisory lock as a fallback) lets one of them evaluate. So if the
worker dies, an API replica still evaluates and raises "worker silent".

Life of an alert (``dedupe_key`` identifies the condition):

* first seen          -> new row, pushed to online admins ("fired")
* seen again          -> same row: ``last_seen_at`` and ``occurrences`` updated, no push
* not seen for ``ALERT_RESOLVE_AFTER_SECONDS`` -> resolved, pushed ("resolved")
* back within ``ALERT_COOLDOWN_SECONDS`` of resolving -> the old row is reopened
  silently: a value flapping around its threshold produces one alert, not a storm
* at most one OPEN row per key (partial unique index), whatever the races

Rules read the database (the source of truth for business state) and the
per-second metrics of all replicas. Several are deliberately about users
being harmed while every HTTP response is a 200 (DQ-6.2): stuck payments,
holds not released, pushes not delivered.
"""

import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.redis import get_redis
from app.monitoring import histogram
from app.realtime.hub import ALERT_CHANNEL

log = logging.getLogger("alerts")

WINDOW_SECONDS = 30
MIN_REQUESTS = 20  # rates over fewer requests are noise
BASELINE_SECONDS = 300
OUTBOX_BACKLOG_ROWS = 100
OUTBOX_MAX_AGE_SECONDS = 5
HOLD_RELEASE_GRACE_SECONDS = 10
SILENT_AFTER_SECONDS = 5
SILENT_LOOKBACK_SECONDS = 300
REFUND_WINDOW_SECONDS = 600  # a late payment keeps the alert open this long


@dataclass
class Finding:
    rule: str
    severity: str  # info | warning | critical
    message: str
    key: str = ""
    details: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.key = self.key or self.rule


def _json(v) -> dict:
    return json.loads(v) if isinstance(v, str) else (v or {})


# ------------------------------------------------------------------- rules
async def _traffic(session: AsyncSession) -> list[Finding]:
    s = get_settings()
    rows = (
        await session.execute(
            text("""SELECT requests, errors_5xx, latency_hist, counters FROM metrics_per_second
                    WHERE service = 'api'
                      AND ts >= date_trunc('second', now()) - make_interval(secs => :w + 1)
                      AND ts < date_trunc('second', now()) - interval '1 second'"""),
            {"w": WINDOW_SECONDS},
        )
    ).all()
    out: list[Finding] = []
    requests = sum(r.requests for r in rows)
    # 503 SERVICE_BUSY is load shedding (too many users, answered fast), not a
    # fault: it gets its own rule so "overloaded" and "broken" never look alike.
    busy = sum(int(_json(r.counters).get("error:SERVICE_BUSY", 0)) for r in rows)
    errors = sum(r.errors_5xx for r in rows) - busy
    if requests >= MIN_REQUESTS and errors / requests > s.alert_5xx_rate_threshold:
        rate = errors / requests
        out.append(Finding("high_5xx_rate", "critical",
                           f"5xx rate {rate:.1%} over the last {WINDOW_SECONDS}s "
                           f"(threshold {s.alert_5xx_rate_threshold:.0%}; overload 503s excluded)",
                           details={"rate": round(rate, 4), "requests": requests,
                                    "errors_5xx": errors}))  # fmt: skip
    if requests >= MIN_REQUESTS and busy / requests > s.alert_overload_rate_threshold:
        rate = busy / requests
        out.append(Finding("overloaded", "warning",
                           f"{rate:.1%} of requests shed with 503 SERVICE_BUSY over the last "
                           f"{WINDOW_SECONDS}s: more traffic than capacity",
                           details={"rate": round(rate, 4), "requests": requests,
                                    "service_busy": busy}))  # fmt: skip
    hist = histogram.merge(_json(r.latency_hist) for r in rows)
    p99 = histogram.quantile(hist, 0.99)
    if requests >= MIN_REQUESTS and p99 is not None and p99 > s.alert_p99_ms_threshold:
        out.append(Finding("high_p99", "warning",
                           f"p99 latency {p99:.0f} ms over the last {WINDOW_SECONDS}s "
                           f"(threshold {s.alert_p99_ms_threshold:.0f} ms)",
                           details={"p99_ms": p99, "requests": requests}))  # fmt: skip
    return out


async def _order_drop(session: AsyncSession) -> list[Finding]:
    """Orders suddenly stop while traffic continues (e.g. every order fails
    with a 409/422 that is 'correct' HTTP but means nobody can buy)."""
    r = (
        await session.execute(
            text("""SELECT
                      coalesce(sum((counters->>'orders_created')::int)
                               FILTER (WHERE ts >= now() - make_interval(secs => :w)), 0) AS now_n,
                      coalesce(sum((counters->>'orders_created')::int)
                               FILTER (WHERE ts < now() - make_interval(secs => :w)), 0) AS base_n,
                      coalesce(sum(requests) FILTER (WHERE ts >= now() - make_interval(secs => :w)),
                               0) AS now_req
                    FROM metrics_per_second
                    WHERE service = 'api' AND ts >= now() - make_interval(secs => :b)"""),
            {"w": WINDOW_SECONDS, "b": BASELINE_SECONDS + WINDOW_SECONDS},
        )
    ).one()
    base_rate = r.base_n / BASELINE_SECONDS
    now_rate = r.now_n / WINDOW_SECONDS
    if base_rate >= 1.0 and now_rate < 0.2 * base_rate and r.now_req >= MIN_REQUESTS:
        return [Finding("order_rate_drop", "warning",
                        f"orders fell to {now_rate:.1f}/s from a {base_rate:.1f}/s baseline "
                        "while requests keep coming",
                        details={"now_per_s": round(now_rate, 2),
                                 "baseline_per_s": round(base_rate, 2)})]  # fmt: skip
    return []


async def _payments(session: AsyncSession) -> list[Finding]:
    s = get_settings()
    r = (
        await session.execute(
            text("""SELECT
                      count(*) FILTER (WHERE status = 'failed'
                                         AND updated_at > now() - interval '2 minutes') AS failed,
                      count(*) FILTER (WHERE status = 'succeeded'
                                         AND updated_at > now() - interval '2 minutes') AS ok,
                      count(*) FILTER (WHERE status = 'pending'
                                         AND created_at < now() - make_interval(secs => :stuck))
                        AS stuck,
                      min(created_at) FILTER (WHERE status = 'pending') AS oldest,
                      count(*) FILTER (WHERE needs_refund
                                         AND updated_at > now() - make_interval(secs => :rw))
                        AS refunds_new,
                      count(*) FILTER (WHERE needs_refund) AS refunds_open
                    FROM payments"""),
            {"stuck": s.alert_payment_stuck_seconds, "rw": REFUND_WINDOW_SECONDS},
        )
    ).one()
    out: list[Finding] = []
    settled = r.failed + r.ok
    if settled >= 10 and r.failed / settled > s.alert_payment_fail_rate_threshold:
        out.append(Finding("payment_fail_rate", "warning",
                           f"{r.failed / settled:.0%} of payments failed in the last 2 minutes",
                           details={"failed": r.failed, "succeeded": r.ok}))  # fmt: skip
    if r.stuck:
        out.append(Finding("payments_stuck", "critical",
                           f"{r.stuck} payment(s) pending for over "
                           f"{s.alert_payment_stuck_seconds}s: buyers paid and are waiting, "
                           "and reconciliation could not settle them",
                           details={"stuck": r.stuck,
                                    "oldest_pending_since": str(r.oldest)}))  # fmt: skip
    if r.refunds_new:
        # Paid, but the hold had already expired: the buyer has no seat. There
        # is no refund flow (README, known issues), so a person must act.
        out.append(Finding("payments_need_refund", "critical",
                           f"{r.refunds_new} payment(s) succeeded after the order expired in the "
                           f"last {REFUND_WINDOW_SECONDS // 60} min: buyers paid but hold no "
                           f"seat; {r.refunds_open} refund(s) waiting in total",
                           details={"new": r.refunds_new,
                                    "open": r.refunds_open}))  # fmt: skip
    return out


async def _pipelines(session: AsyncSession) -> list[Finding]:
    r = (
        await session.execute(
            text("""SELECT
                      (SELECT count(*) FROM outbox WHERE published_at IS NULL) AS backlog,
                      (SELECT extract(epoch FROM now() - min(created_at)) FROM outbox
                       WHERE published_at IS NULL) AS oldest_s,
                      (SELECT count(*) FROM orders WHERE status = 'pending_payment'
                         AND hold_expires_at < now() - make_interval(secs => :grace))
                        AS overdue"""),
            {"grace": HOLD_RELEASE_GRACE_SECONDS},
        )
    ).one()
    out: list[Finding] = []
    oldest = float(r.oldest_s or 0)
    if r.backlog > OUTBOX_BACKLOG_ROWS or oldest > OUTBOX_MAX_AGE_SECONDS:
        out.append(Finding("outbox_backlog", "warning",
                           f"{r.backlog} seat change(s) not pushed yet, oldest {oldest:.0f}s: "
                           "viewers see stale seat maps",
                           details={"backlog": r.backlog,
                                    "oldest_seconds": round(oldest, 1)}))  # fmt: skip
    if r.overdue:
        out.append(Finding("holds_not_released", "critical",
                           f"{r.overdue} expired hold(s) not released: seats look taken "
                           "but nobody is paying for them",
                           details={"overdue": r.overdue}))  # fmt: skip
    return out


async def _processes(session: AsyncSession) -> list[Finding]:
    s = get_settings()
    rows = (
        await session.execute(
            text("""SELECT instance_id, service,
                           extract(epoch FROM now() - max(db_received_at)) AS silent_for,
                           (array_agg(counters ? 'stopped' ORDER BY ts DESC))[1] AS stopped,
                           min(extract(epoch FROM db_received_at - ts)) FILTER (
                             WHERE db_received_at > now() - interval '30 seconds') - 1 AS skew,
                           max((counters->>'logs_dropped')::int) FILTER (
                             WHERE db_received_at > now() - interval '30 seconds') AS dropped_max,
                           min((counters->>'logs_dropped')::int) FILTER (
                             WHERE db_received_at > now() - interval '30 seconds') AS dropped_min
                    FROM metrics_per_second
                    WHERE db_received_at > now() - make_interval(secs => :lookback)
                    GROUP BY instance_id, service"""),
            {"lookback": SILENT_LOOKBACK_SECONDS},
        )
    ).all()
    out: list[Finding] = []
    for r in rows:
        name = f"{r.service} {r.instance_id}"
        silent = float(r.silent_for)
        if r.stopped:
            # Its last report said it was shutting down (deploy, scale-down,
            # restart): silence is expected. A crash never sends that report.
            continue
        if silent > SILENT_AFTER_SECONDS:
            out.append(Finding("instance_silent", "critical",
                               f"{name} has not reported for {silent:.0f}s",
                               key=f"instance_silent:{r.instance_id}",
                               details={"instance_id": r.instance_id, "service": r.service,
                                        "silent_seconds": round(silent, 1)}))  # fmt: skip
        if r.skew is not None and abs(float(r.skew)) > s.alert_clock_skew_seconds:
            out.append(Finding("clock_skew", "warning",
                               f"{name} clock is {float(r.skew):+.1f}s off the database clock: "
                               "its traffic is charted at the wrong time",
                               key=f"clock_skew:{r.instance_id}",
                               details={"instance_id": r.instance_id,
                                        "skew_seconds": round(float(r.skew), 1)}))  # fmt: skip
        if (r.dropped_max or 0) > (r.dropped_min or 0):
            out.append(Finding("logs_dropped", "warning",
                               f"{name} dropped {r.dropped_max - r.dropped_min} log line(s) in "
                               "30s: the log queue is full",
                               key=f"logs_dropped:{r.instance_id}",
                               details={"instance_id": r.instance_id}))  # fmt: skip
    return out


RULES = (_traffic, _order_drop, _payments, _pipelines, _processes)


async def evaluate(session: AsyncSession) -> list[Finding]:
    findings: list[Finding] = []
    for rule in RULES:
        try:
            findings.extend(await rule(session))
        except Exception:  # one broken rule must not silence the others
            log.exception("alert rule %s failed", rule.__name__)
            await session.rollback()
    return findings


# ------------------------------------------------------------ persistence
_COLUMNS = """id, rule, severity, message, details, dedupe_key, fired_at, last_seen_at,
              resolved_at, acked_at, acked_by, occurrences"""


async def apply(session: AsyncSession, findings: list[Finding]) -> list[tuple[str, dict]]:
    """Record findings; returns the (event, alert) pairs to push."""
    s = get_settings()
    events: list[tuple[str, dict]] = []
    for f in findings:
        params = {"k": f.key, "rule": f.rule, "sev": f.severity, "msg": f.message,
                  "d": json.dumps(f.details, default=str)}  # fmt: skip
        still = (
            await session.execute(
                text("""UPDATE alerts SET last_seen_at = now(), occurrences = occurrences + 1,
                                          message = :msg, details = CAST(:d AS jsonb),
                                          severity = :sev
                        WHERE dedupe_key = :k AND resolved_at IS NULL RETURNING id"""),
                params,
            )
        ).first()
        if still:
            continue
        try:
            async with session.begin_nested():
                reopened = (
                    await session.execute(
                        text(f"""UPDATE alerts SET resolved_at = NULL, last_seen_at = now(),
                                                   occurrences = occurrences + 1, message = :msg,
                                                   details = CAST(:d AS jsonb)
                                WHERE id = (SELECT id FROM alerts WHERE dedupe_key = :k
                                              AND resolved_at > now() - make_interval(secs => :cd)
                                            ORDER BY resolved_at DESC LIMIT 1)
                                RETURNING {_COLUMNS}"""),
                        {**params, "cd": s.alert_cooldown_seconds},
                    )
                ).first()
                if reopened:  # flapping: back on the same row, no new notification
                    continue
                fired = (
                    await session.execute(
                        text(f"""INSERT INTO alerts (rule, severity, message, details, dedupe_key)
                                 VALUES (:rule, :sev, :msg, CAST(:d AS jsonb), :k)
                                 ON CONFLICT (dedupe_key) WHERE resolved_at IS NULL DO NOTHING
                                 RETURNING {_COLUMNS}"""),
                        params,
                    )
                ).first()
        except IntegrityError:  # another evaluator opened it a moment ago
            continue
        if fired:
            events.append(("fired", dict(fired._mapping)))
    resolved = (
        await session.execute(
            text(f"""UPDATE alerts SET resolved_at = now()
                     WHERE resolved_at IS NULL
                       AND last_seen_at < now() - make_interval(secs => :after)
                     RETURNING {_COLUMNS}"""),
            {"after": s.alert_resolve_after_seconds},
        )
    ).all()
    events.extend(("resolved", dict(r._mapping)) for r in resolved)
    await session.commit()
    return events


async def _publish(events: list[tuple[str, dict]]) -> None:
    for event, alert in events:
        level = logging.ERROR if alert["severity"] == "critical" else logging.WARNING
        log.log(level if event == "fired" else logging.INFO, "alert %s: %s", event,
                alert["message"], extra={"extra_fields": {"alert_id": alert["id"],
                                                          "rule": alert["rule"]}})  # fmt: skip
        try:
            await get_redis().publish(ALERT_CHANNEL, json.dumps(
                {"type": "alert", "event": event, "alert": alert}, default=str))  # fmt: skip
        except Exception:
            log.warning("could not push alert %s; admins see it on the next poll", alert["id"])


async def _won_round() -> bool:
    """One evaluator per interval across all processes."""
    ttl_ms = int(get_settings().alert_eval_interval_seconds * 1000 * 0.9)
    try:
        return bool(await get_redis().set("alerts:eval", "1", nx=True, px=ttl_ms))
    except Exception:
        return True  # Redis down: fall back to the advisory lock alone


async def evaluate_alerts() -> list[tuple[str, dict]]:
    """Periodic task (worker and API replicas). Returns what was pushed."""
    if not await _won_round():
        return []
    async with get_sessionmaker()() as session:
        leader = (
            await session.execute(text("SELECT pg_try_advisory_xact_lock(hashtext('alerts'))"))
        ).scalar_one()
        if not leader:
            return []
        events = await apply(session, await evaluate(session))
    await _publish(events)
    return events
