#!/usr/bin/env python3
"""kill -9 drill against the running Docker Compose stack (DESIGN.md Q2.1-2.2).

    docker compose up -d --build
    python3 scripts/drill_kill9.py

Standard library only (runs with the python3 that ships with macOS).

Drill A, the most dangerous window: the provider has charged, our database
does not know yet. Every API replica is killed (SIGKILL) right after a
payment starts, so its success callback cannot be delivered. Expected: the
worker's reconciliation asks the provider and marks the order paid, with the
API still down; nobody has to intervene.

Drill B, the push window: the worker (outbox relay) is killed, a seat change
is committed, the worker is restarted. Expected: the change is published
after the restart; nothing is lost.

Prints a timeline with measured convergence times; paste it into DESIGN.md Q2.2.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = "http://localhost:8080"
CALLBACK_DELAY_MS = 4000  # gives the kill time to land before the callback is due
T0 = time.monotonic()


def say(msg: str) -> None:
    print(f"[{time.monotonic() - T0:6.1f}s] {msg}", flush=True)


def compose(*args: str, env: dict | None = None) -> str:
    out = subprocess.run(["docker", "compose", *args], capture_output=True, text=True,
                         env={**os.environ, **(env or {})})  # fmt: skip
    if out.returncode != 0:
        sys.exit(f"docker compose {' '.join(args)} failed:\n{out.stderr}")
    return out.stdout


def sql(query: str) -> str:
    return compose("exec", "-T", "postgres", "psql", "-U", "hctm", "-d", "hctm", "-tAc",
                   query).strip()  # fmt: skip


def http(method: str, path: str, body: dict | None = None, token: str | None = None,
         headers: dict | None = None) -> tuple[int, dict]:  # fmt: skip
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, _json(r.read())
    except urllib.error.HTTPError as e:  # 4xx/5xx; a 502 from nginx is HTML
        return e.code, _json(e.read())


def _json(raw: bytes) -> dict:
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


def wait_until(check, timeout: float, what: str, step: float = 0.25) -> float:
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if check():
            return time.monotonic() - start
        time.sleep(step)
    sys.exit(f"TIMEOUT after {timeout:.0f}s waiting for: {what}")


def api_up() -> bool:
    try:
        return http("GET", "/healthz")[0] == 200
    except OSError:
        return False


def restart_proxy() -> None:
    # nginx resolves container addresses at start-up; restart it after the
    # containers behind it were recreated so it does not keep stale IPs.
    compose("restart", "proxy")
    wait_until(api_up, 60, "API reachable through the proxy")


def drill_user() -> str:
    email = f"drill-{uuid.uuid4().hex[:8]}@hctm.local"
    code, _ = http("POST", "/api/v1/auth/register",
                   {"email": email, "password": "Drill#2026", "display_name": "drill"})
    assert code == 201, f"register failed: {code}"
    code, body = http("POST", "/api/v1/auth/login", {"email": email, "password": "Drill#2026"})
    assert code == 200, f"login failed: {code}"
    return body["access_token"]


def free_seat() -> tuple[int, int]:
    row = sql("""SELECT e.id || ',' || min(s.id) FROM events e JOIN seats s ON s.event_id = e.id
                 WHERE e.status = 'published' AND e.sale_start_at <= now()
                   AND now() < e.sale_end_at AND s.status = 'available'
                 GROUP BY e.id ORDER BY e.id LIMIT 1""")
    if not row:
        sys.exit("No published event on sale with a free seat (see README: 購票流程).")
    event_id, seat_id = map(int, row.split(","))
    return event_id, seat_id


def place_order(token: str, event_id: int, seat_id: int) -> int:
    code, body = http("POST", f"/api/v1/events/{event_id}/orders", {"seat_ids": [seat_id]},
                      token, {"Idempotency-Key": str(uuid.uuid4())})  # fmt: skip
    assert code == 201, f"order failed: {code} {body}"
    return body["id"]


def drill_a(token: str) -> None:
    print("\n=== Drill A: SIGKILL every API replica while a charge is in flight ===")
    say(f"payment-mock: callback delay {CALLBACK_DELAY_MS} ms for this drill")
    compose("up", "-d", "--wait", "payment-mock",
            env={"PAYMENT_MOCK_CALLBACK_DELAY_MS": str(CALLBACK_DELAY_MS)})
    restart_proxy()

    event_id, seat_id = free_seat()
    order_id = place_order(token, event_id, seat_id)
    code, pay = http("POST", f"/api/v1/orders/{order_id}/payments", {"outcome": "success"}, token)
    assert code == 200, f"payment start failed: {code} {pay}"
    t_charge = time.monotonic()
    say(f"order {order_id} (event {event_id}, seat {seat_id}): payment {pay['payment_id']} started")

    compose("kill", "-s", "SIGKILL", "api")
    compose("stop", "-t", "0", "api")  # keep them down (no auto-restart)
    say("all API replicas killed with SIGKILL (and kept down)")

    status = lambda: sql(f"SELECT status FROM orders WHERE id = {order_id}")  # noqa: E731
    assert status() == "pending_payment", "the callback beat the kill; rerun the drill"
    say(f"provider charges at ~{CALLBACK_DELAY_MS / 1000:.0f}s; its callbacks will fail")

    wait_until(lambda: status() == "paid", 90, "order paid by reconciliation")
    converge = time.monotonic() - t_charge
    say(f"order {order_id} is PAID with the API still down "
        f"(converged {converge:.1f}s after the charge started)")  # fmt: skip
    hold = sql(f"SELECT round(extract(epoch FROM hold_expires_at - now())) FROM orders "
               f"WHERE id = {order_id}")  # fmt: skip
    say(f"seat hold had {hold}s left: settled well before it could be resold")

    compose("start", "api")
    restart_proxy()
    code, body = http("GET", f"/api/v1/orders/{order_id}", token=token)
    say(f"API back: GET /orders/{order_id} -> {code} status={body.get('status')}")
    seat = sql(f"SELECT status FROM seats WHERE id = {seat_id}")
    refunds = sql("SELECT count(*) FROM payments WHERE needs_refund")
    say(f"seat {seat_id} is {seat}; payments needing refund: {refunds}")

    compose("up", "-d", "--wait", "payment-mock")  # back to the normal delay
    restart_proxy()
    print(f"RESULT A: converged in {converge:.1f}s, no manual step, API was down throughout.")


def drill_b(token: str) -> None:
    print("\n=== Drill B: SIGKILL the worker (outbox relay) around a seat change ===")
    compose("kill", "-s", "SIGKILL", "worker")
    compose("stop", "-t", "0", "worker")
    say("worker killed with SIGKILL (and kept down)")
    event_id, seat_id = free_seat()
    order_id = place_order(token, event_id, seat_id)
    pending = sql("SELECT count(*) FROM outbox WHERE published_at IS NULL")
    say(f"order {order_id} committed; outbox rows waiting to be pushed: {pending}")
    time.sleep(3)
    still = sql("SELECT count(*) FROM outbox WHERE published_at IS NULL")
    say(f"3s later, worker still down: {still} waiting (delayed, not lost)")
    t_start = time.monotonic()
    compose("start", "worker")
    say("worker restarted")
    took = wait_until(lambda: sql("SELECT count(*) FROM outbox WHERE published_at IS NULL") == "0",
                      60, "outbox drained")  # fmt: skip
    say(f"outbox drained {took:.1f}s after the restart command "
        f"({time.monotonic() - t_start:.1f}s incl. container start)")  # fmt: skip
    code, _ = http("POST", f"/api/v1/orders/{order_id}/cancel", token=token)
    say(f"cleanup: cancelled order {order_id} -> {code}")
    print(f"RESULT B: every committed change was pushed after restart ({took:.1f}s).")


def main() -> None:
    if not api_up():
        sys.exit("Stack not reachable on http://localhost:8080 - run: docker compose up -d --build")
    token = drill_user()
    drill_a(token)
    drill_b(token)
    print("\nDone. Paste the output above into DESIGN.md Q2.2.")


if __name__ == "__main__":
    main()
