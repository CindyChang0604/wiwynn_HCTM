"""System-wide metrics: every replica's per-second rows combined (F4-01, DQ-6.1, DQ-6.3).

* Counts (requests, 4xx, 5xx, business counters, connections) are SUMMED per
  second across API replicas. Rates are computed from the summed numerator
  and denominator, never averaged.
* Percentiles come from the MERGED latency histogram of all replicas (and,
  for the summary, of all seconds in the window). See histogram.py.
* Time is the bucket second each replica assigned with its own wall clock;
  the window itself is chosen with the database clock.

Two honesty markers so a chart is never silently wrong:

* ``partial``: a second for which some replica that is still reporting has
  not delivered its row yet (it flushes once per second, so the newest
  second or two are usually partial). A chart should dim these points
  instead of showing a fake dip.
* ``instances[*].clock_skew_seconds``: how far a process's clock is behind
  (positive) or ahead (negative) of the database clock, estimated as the
  smallest ``db_received_at - (ts + 1 s)`` over its recent rows (a row cannot
  arrive before its second ends, so the minimum strips the flush delay). A
  replica 20 s behind files its traffic 20 s in the past: past points get
  backfilled, the newest seconds look low, and every second after its
  newest row is ``partial``. The alert rule (segment 3) fires on skew.
"""

import json
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.monitoring import histogram

REPORTING_WITHIN_SECONDS = 5  # a process that delivered a row this recently is alive
SKEW_LOOKBACK_SECONDS = 30


def _json(v) -> dict:
    return json.loads(v) if isinstance(v, str) else (v or {})


def _point(ts: datetime) -> dict:
    return {"ts": ts, "requests": 0, "errors_4xx": 0, "errors_5xx": 0, "ws_connections": 0,
            "hist": {}, "counters": {}, "instances": 0}  # fmt: skip


def _finish(p: dict) -> dict:
    hist = p.pop("hist")
    n = p["requests"]
    p["rps"] = n  # one-second buckets: requests in the second == requests per second
    p["error_rate"] = round((p["errors_4xx"] + p["errors_5xx"]) / n, 4) if n else 0.0
    p["error_5xx_rate"] = round(p["errors_5xx"] / n, 4) if n else 0.0
    for name, q in (("p50_ms", 0.5), ("p95_ms", 0.95), ("p99_ms", 0.99)):
        p[name] = histogram.quantile(hist, q)
    return p


async def instances(session: AsyncSession) -> list[dict]:
    """Every process seen recently: liveness and clock skew."""
    rows = (
        await session.execute(
            text("""SELECT instance_id, service, max(ts) AS last_ts,
                           extract(epoch FROM now() - max(db_received_at)) AS silent_for,
                           (array_agg(counters ? 'stopped' ORDER BY ts DESC))[1] AS stopped,
                           min(extract(epoch FROM db_received_at - ts)) - 1 AS skew
                    FROM metrics_per_second
                    WHERE db_received_at > now() - make_interval(secs => :lookback)
                    GROUP BY instance_id, service ORDER BY service, instance_id"""),
            {"lookback": SKEW_LOOKBACK_SECONDS},
        )
    ).all()
    return [
        {"instance_id": r.instance_id, "service": r.service, "last_ts": r.last_ts,
         "silent_for_seconds": round(float(r.silent_for), 1),
         "reporting": float(r.silent_for) <= REPORTING_WITHIN_SECONDS,
         "stopped": bool(r.stopped),  # shut down gracefully; not an outage
         "clock_skew_seconds": round(float(r.skew), 1)}
        for r in rows
    ]  # fmt: skip


async def system_metrics(session: AsyncSession, seconds: int = 60, summary_seconds: int = 10):
    """The last ``seconds`` of system-wide points (oldest first) and a summary."""
    procs = await instances(session)
    bounds = (
        await session.execute(
            text("""SELECT date_trunc('second', now()) - make_interval(secs => :n) AS start,
                           date_trunc('second', now()) AS stop"""),
            {"n": seconds},
        )
    ).one()
    rows = (
        await session.execute(
            text("""SELECT ts, instance_id, requests, errors_4xx, errors_5xx, ws_connections,
                           latency_hist, counters
                    FROM metrics_per_second
                    WHERE service = 'api' AND ts >= :start AND ts < :stop
                    ORDER BY ts"""),
            {"start": bounds.start, "stop": bounds.stop},
        )
    ).all()

    points: dict[datetime, dict] = {}
    for r in rows:
        p = points.setdefault(r.ts, _point(r.ts))
        p["requests"] += r.requests
        p["errors_4xx"] += r.errors_4xx
        p["errors_5xx"] += r.errors_5xx
        p["ws_connections"] += r.ws_connections
        p["instances"] += 1
        p["hist"] = histogram.merge([p["hist"], _json(r.latency_hist)])
        for k, v in _json(r.counters).items():
            if k != "ws_connections" and isinstance(v, int | float):
                p["counters"][k] = p["counters"].get(k, 0) + v

    # Zero-fill: a second with no row at all is a real gap, shown as zero.
    series = []
    t = bounds.start
    while t < bounds.stop:
        series.append(points.get(t) or _point(t))
        t += timedelta(seconds=1)

    # Seconds after the newest row of any API replica that is still reporting
    # are incomplete.
    live_last = [p["last_ts"] for p in procs if p["service"] == "api" and p["reporting"]]
    complete_until = min(live_last) if live_last else None
    for p in series:
        p["partial"] = complete_until is None or p["ts"] > complete_until

    # Summary: the last ``summary_seconds`` COMPLETE seconds, histograms merged.
    done = [p for p in series if not p["partial"]][-summary_seconds:]
    summary = _summary(done)
    out = [_finish(p) for p in series]
    if out:
        summary["ws_connections"] = next(
            (p["ws_connections"] for p in reversed(out) if not p["partial"]), 0
        )
    # Business state, not a per-second rate: buyers who paid after their hold
    # expired and hold no seat (no refund flow yet; a person must act).
    pending_refunds = (
        await session.execute(text("SELECT count(*) FROM payments WHERE needs_refund"))
    ).scalar_one()
    return {
        "window_seconds": seconds,
        "complete_until": complete_until,
        "points": out,
        "summary": summary,
        "instances": procs,
        "pending_refunds": pending_refunds,
    }


def _summary(points: list[dict]) -> dict:
    n = len(points)
    total = _point(points[-1]["ts"]) if points else None
    if total is None:
        return {"seconds": 0, "rps": 0.0, "error_rate": 0.0, "error_5xx_rate": 0.0,
                "p50_ms": None, "p95_ms": None, "p99_ms": None, "counters": {}}  # fmt: skip
    for p in points:
        total["requests"] += p["requests"]
        total["errors_4xx"] += p["errors_4xx"]
        total["errors_5xx"] += p["errors_5xx"]
        total["hist"] = histogram.merge([total["hist"], p["hist"]])
        for k, v in p["counters"].items():
            total["counters"][k] = total["counters"].get(k, 0) + v
    s = _finish(total)
    return {
        "seconds": n,
        "requests": s["requests"],
        "rps": round(s["requests"] / n, 2),
        "error_rate": s["error_rate"],
        "error_5xx_rate": s["error_5xx_rate"],
        "p50_ms": s["p50_ms"],
        "p95_ms": s["p95_ms"],
        "p99_ms": s["p99_ms"],
        "counters": s["counters"],
    }
