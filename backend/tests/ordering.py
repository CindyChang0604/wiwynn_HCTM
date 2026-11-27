"""Helpers for order tests: an event on sale, buyers, and order calls."""

import uuid

import httpx

from app.payments import provider

PASSWORD = "password123"


async def on_sale_event(
    db, owner_id: int, zones: dict[str, tuple[int, int]] | None = None
) -> tuple[int, dict[str, list[int]]]:
    """A published event currently on sale.

    ``zones`` maps zone_code -> (price, seat count). Returns (event_id,
    {zone_code: [seat ids in allocation order]}).
    """
    zones = zones or {"A": (1000, 10), "B": (2010, 10)}
    event_id = await db.fetchval(
        """INSERT INTO events (owner_id, title, category, venue, sale_start_at, sale_end_at,
                               status, published_at)
           VALUES ($1, 'Show', 'concert', 'Arena', now() - interval '1 hour',
                   now() + interval '1 day', 'published', now()) RETURNING id""",
        owner_id,
    )
    seats: dict[str, list[int]] = {}
    for code, (price, count) in zones.items():
        zone_id = await db.fetchval(
            "INSERT INTO zones (event_id, zone_code, price) VALUES ($1, $2, $3) RETURNING id",
            event_id, code, price,
        )  # fmt: skip
        rows = await db.fetch(
            """INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number)
               SELECT $1, $2, $3, 'R1', n FROM generate_series(1, $4) n
               RETURNING id""",
            event_id, zone_id, code, count,
        )  # fmt: skip
        seats[code] = sorted(r["id"] for r in rows)
    return event_id, seats


async def token(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def key() -> str:
    return str(uuid.uuid4())


async def order(client, headers, event_id, body, idem: str | None = None):
    return await client.post(
        f"/api/v1/events/{event_id}/orders",
        json=body,
        headers={**headers, "Idempotency-Key": idem or key()},
    )


async def callback(client, payment_id: str, order_id: int, status: str, amount: int, sign=True):
    import json

    raw = json.dumps(
        {"payment_id": payment_id, "order_id": order_id, "status": status, "amount": amount}
    ).encode()
    headers = {"Content-Type": "application/json"}
    if sign:
        headers["X-Payment-Signature"] = provider.sign(raw)
    return await client.post("/api/v1/payments/callback", content=raw, headers=headers)
