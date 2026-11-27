"""Payment reconciliation: a charge whose callback never arrived is still
settled, exactly once, before the hold expires (DESIGN.md Q2.1-2.2)."""

import pytest

from app.core.errors import AppError
from app.payments import provider, reconcile
from app.realtime import relay
from tests.ordering import callback, on_sale_event, order


@pytest.fixture
def provider_side(monkeypatch):
    """What the provider would answer to a status query, per payment id."""
    answers: dict[str, dict | None | Exception] = {}

    async def fake_create(payment_id, order_id, amount, outcome):
        return f"http://pay/{payment_id}"

    async def fake_get(payment_id):
        a = answers.get(payment_id)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(provider, "create_payment", fake_create)
    monkeypatch.setattr(provider, "get_payment", fake_get)
    return answers


@pytest.fixture
async def lost_callback(client, db, make_user, login, provider_side):
    """A payment the provider settled, whose callback we never received."""
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    h = await login("buyer@x.com")
    o = (await order(client, h, event_id, {"seat_ids": seats["A"][:2]})).json()
    p = (await client.post(f"/api/v1/orders/{o['id']}/payments", json={}, headers=h)).json()
    await db.execute("UPDATE payments SET created_at = now() - interval '1 minute'")
    pid = p["payment_id"]
    return {"order": o, "pid": pid, "amount": p["amount"], "seats": seats["A"][:2],
            "event": event_id, "answer": lambda a: provider_side.__setitem__(pid, a)}  # fmt: skip


def _settled(ctx, status):
    return {"payment_id": ctx["pid"], "order_id": ctx["order"]["id"], "status": status,
            "amount": ctx["amount"]}  # fmt: skip


async def _order(db, ctx):
    return await db.fetchval("SELECT status FROM orders WHERE id = $1", ctx["order"]["id"])


async def test_charged_without_callback_becomes_paid(lost_callback, db):
    lost_callback["answer"](_settled(lost_callback, "succeeded"))
    assert await reconcile.reconcile_payments() == {"paid": 1}
    assert await _order(db, lost_callback) == "paid"
    seats = await db.fetch("SELECT status FROM seats WHERE id = ANY($1)", lost_callback["seats"])
    assert {r["status"] for r in seats} == {"sold"}
    # ...and watchers are told, through the normal outbox path
    assert await relay.relay_once() == 2  # held, then sold
    assert await reconcile.reconcile_payments() == {}  # nothing pending any more


async def test_failed_charge_leaves_the_order_payable(lost_callback, db):
    lost_callback["answer"](_settled(lost_callback, "failed"))
    assert await reconcile.reconcile_payments() == {"failed": 1}
    assert await _order(db, lost_callback) == "pending_payment"
    assert await db.fetchval("SELECT status FROM payments") == "failed"


async def test_still_pending_or_unreachable_is_asked_again(lost_callback, db):
    lost_callback["answer"]({**_settled(lost_callback, "pending")})
    assert await reconcile.reconcile_payments() == {"still_pending": 1}
    lost_callback["answer"](AppError(503, "PAYMENT_PROVIDER_UNAVAILABLE", "down"))
    assert await reconcile.reconcile_payments() == {"unreachable": 1}
    assert await db.fetchval("SELECT status FROM payments") == "pending"


async def test_recent_payments_are_left_to_the_callback(lost_callback, db):
    await db.execute("UPDATE payments SET created_at = now()")
    lost_callback["answer"](_settled(lost_callback, "succeeded"))
    assert await reconcile.reconcile_payments() == {}


async def test_unknown_to_the_provider_fails_only_after_a_long_wait(lost_callback, db):
    lost_callback["answer"](None)
    assert await reconcile.reconcile_payments() == {"unknown": 1}
    await db.execute("UPDATE payments SET created_at = now() - interval '1 hour'")
    assert await reconcile.reconcile_payments() == {"unknown_failed": 1}
    assert await db.fetchval("SELECT status FROM payments") == "failed"


async def test_callback_and_reconciliation_settle_once(lost_callback, client, db):
    """The callback arrives after all (or races reconciliation): one settlement only."""
    lost_callback["answer"](_settled(lost_callback, "succeeded"))
    assert await reconcile.reconcile_payments() == {"paid": 1}
    r = await callback(client, lost_callback["pid"], lost_callback["order"]["id"], "succeeded",
                       lost_callback["amount"])  # fmt: skip
    assert r.json() == {"result": "duplicate"}
    assert await db.fetchval("SELECT count(*) FROM seat_events WHERE to_status = 'sold'") == 2


async def test_charge_found_after_the_hold_expired_is_flagged_for_refund(lost_callback, db):
    from app.orders.service import expire_holds

    await db.execute("UPDATE orders SET hold_expires_at = now() - interval '1 second'")
    await expire_holds()
    lost_callback["answer"](_settled(lost_callback, "succeeded"))
    assert await reconcile.reconcile_payments() == {"refund": 1}
    assert await db.fetchval("SELECT needs_refund FROM payments") is True
    assert await _order(db, lost_callback) == "expired"


async def test_amount_mismatch_needs_a_human(lost_callback, db):
    lost_callback["answer"]({**_settled(lost_callback, "succeeded"), "amount": 1})
    assert await reconcile.reconcile_payments() == {"error": 1}
    assert await db.fetchval("SELECT status FROM payments") == "pending"
