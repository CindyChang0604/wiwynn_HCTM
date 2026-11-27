"""Client for the mock payment provider, and callback signature checks (F3-06).

The provider calls back ``POST /api/v1/payments/callback`` with the raw JSON
body signed as ``X-Payment-Signature: sha256=<hex HMAC-SHA256(secret, body)>``.
The callback has no user token; the signature is its authentication.
"""

import hashlib
import hmac
import logging

import httpx

from app.core.config import get_settings
from app.core.context import get_request_id
from app.core.errors import AppError

log = logging.getLogger("payments")

_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(5.0))
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


def sign(body: bytes) -> str:
    secret = get_settings().payment_callback_secret.encode()
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


def verify(body: bytes, signature: str | None) -> None:
    if not signature or not hmac.compare_digest(sign(body), signature):
        raise AppError(401, "INVALID_SIGNATURE", "Invalid callback signature")


async def create_payment(payment_id: str, order_id: int, amount: int, outcome: str | None) -> str:
    """Ask the provider to start a payment. Returns the provider's pay URL."""
    s = get_settings()
    try:
        r = await _http().post(
            f"{s.payment_mock_url}/payments",
            json={
                "payment_id": payment_id,
                "order_id": order_id,
                "amount": amount,
                "outcome": outcome,
                "callback_url": s.payment_callback_url,
            },
            headers={"X-Request-ID": get_request_id()},
        )
        r.raise_for_status()
    except httpx.HTTPError as exc:
        log.error("payment provider unavailable: %s", exc)
        raise AppError(
            503, "PAYMENT_PROVIDER_UNAVAILABLE", "Payment provider unavailable",
            "Please try again in a moment.",
        ) from exc  # fmt: skip
    return f"{s.payment_public_base_url}/payment-mock/pay/{payment_id}"


async def get_payment(payment_id: str) -> dict | None:
    """Ask the provider for a payment's status (reconciliation). None if the
    provider has no such payment; AppError 503 if it cannot be reached."""
    try:
        r = await _http().get(
            f"{get_settings().payment_mock_url}/payments/{payment_id}",
            headers={"X-Request-ID": get_request_id()},
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise AppError(503, "PAYMENT_PROVIDER_UNAVAILABLE", "Payment provider unavailable") from exc
    return r.json()
