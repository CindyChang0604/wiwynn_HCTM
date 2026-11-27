#!/usr/bin/env python3
"""Alert injection drill: users harmed while every response is a 200 (DESIGN.md Q6.2).

    docker compose up -d --build
    python3 scripts/drill_alert.py

The payment provider is made to accept payments and then never settle them
(a 10-minute processing delay). Every API call the buyer makes succeeds; the
5xx rate stays at zero; yet the buyer has paid and is waiting. The drill
measures how long until the ``payments_stuck`` alert reaches admins.

Standard library only; reuses the helpers of scripts/drill_kill9.py.
"""

import sys
import time

from drill_kill9 import (
    compose,
    drill_user,
    free_seat,
    http,
    place_order,
    restart_proxy,
    say,
    wait_until,
)

STUCK_DELAY_MS = 600_000  # the provider "takes" 10 minutes


def admin_token() -> str:
    code, body = http("POST", "/api/v1/auth/login",
                      {"email": "admin@hctm.local", "password": "Admin#2026"})  # fmt: skip
    if code != 200:
        sys.exit("Admin login failed: is the seed account admin@hctm.local / Admin#2026 present?")
    return body["access_token"]


def open_alert(admin: str, rule: str) -> dict | None:
    _, alerts = http("GET", "/api/v1/admin/alerts?state=open", token=admin)
    return next((a for a in alerts if a["rule"] == rule), None)


def main() -> None:
    admin = admin_token()
    buyer = drill_user()
    print("\n=== Drill: the payment provider stops settling (no errors anywhere) ===")
    say(f"payment-mock: settle after {STUCK_DELAY_MS // 60000} minutes")
    compose("up", "-d", "--wait", "payment-mock",
            env={"PAYMENT_MOCK_CALLBACK_DELAY_MS": str(STUCK_DELAY_MS)})  # fmt: skip
    restart_proxy()
    try:
        event_id, seat_id = free_seat()
        order_id = place_order(buyer, event_id, seat_id)
        code, pay = http("POST", f"/api/v1/orders/{order_id}/payments", {"outcome": "success"},
                         buyer)  # fmt: skip
        assert code == 200, f"payment start failed: {code} {pay}"
        t_pay = time.monotonic()
        say(f"order {order_id}: payment started -> {code}; the buyer saw only successes")

        def stuck() -> bool:
            return open_alert(admin, "payments_stuck") is not None

        wait_until(stuck, 120, "payments_stuck alert", step=1.0)
        took = time.monotonic() - t_pay
        alert = open_alert(admin, "payments_stuck")
        _, m = http("GET", "/api/v1/admin/metrics?seconds=60", token=admin)
        say(f"ALERT {alert['severity']}: {alert['message']}")
        say(f"meanwhile the charts: 5xx rate {m['summary']['error_5xx_rate']:.1%}, "
            f"p99 {m['summary']['p99_ms']} ms")  # fmt: skip
        print(
            f"RESULT: alert {took:.1f}s after the payment started "
            "(threshold ALERT_PAYMENT_STUCK_SECONDS=60 + evaluation every 2 s)."
        )
        code, _ = http("POST", f"/api/v1/orders/{order_id}/cancel", token=buyer)
        say(f"cleanup: cancelled order {order_id} -> {code}")
    finally:
        compose("up", "-d", "--wait", "payment-mock")  # normal delay again
        restart_proxy()
        say("payment-mock restored")
    print(
        "\nThe alert resolves by itself once reconciliation closes the payment "
        "(the restarted mock no longer knows it: marked failed after 5 minutes)."
    )


if __name__ == "__main__":
    main()
