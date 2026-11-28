from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

OrderStatus = Literal["pending_payment", "paid", "cancelled", "expired"]


class OrderCreate(BaseModel):
    """Either pick seats (`seat_ids`) or let the system allocate them
    (`zone_code` + `quantity`). 1-4 tickets per order."""

    seat_ids: list[int] | None = Field(None, min_length=1, max_length=4)
    zone_code: str | None = Field(None, min_length=1, max_length=20)
    quantity: int | None = Field(None, ge=1, le=4)

    @model_validator(mode="after")
    def _one_mode(self) -> "OrderCreate":
        by_seat = self.seat_ids is not None
        by_zone = self.zone_code is not None or self.quantity is not None
        if by_seat == by_zone:
            raise ValueError("send either seat_ids, or zone_code with quantity")
        if by_zone and (self.zone_code is None or self.quantity is None):
            raise ValueError("zone_code and quantity must be sent together")
        if by_seat and len(set(self.seat_ids)) != len(self.seat_ids):
            raise ValueError("seat_ids must not repeat")
        return self

    @property
    def count(self) -> int:
        return len(self.seat_ids) if self.seat_ids is not None else int(self.quantity)


class OrderItemOut(BaseModel):
    seat_id: int
    zone_code: str
    row_label: str
    seat_number: int
    unit_price: int


class PaymentOut(BaseModel):
    payment_id: str
    status: Literal["pending", "succeeded", "failed"]
    amount: int
    needs_refund: bool
    created_at: datetime


class OrderOut(BaseModel):
    id: int
    event_id: int
    event_title: str
    user_id: int
    status: OrderStatus
    quantity: int
    subtotal: int = Field(description="Sum of ticket prices (TWD).")
    service_fee: int = Field(description="5% of subtotal, rounded half-up to whole TWD.")
    total: int
    hold_expires_at: datetime = Field(
        description="Seats are released if not paid by this time (database clock)."
    )
    created_at: datetime
    paid_at: datetime | None
    closed_at: datetime | None
    items: list[OrderItemOut]
    payments: list[PaymentOut]


class PaymentCreate(BaseModel):
    outcome: Literal["success", "failure"] | None = Field(
        None,
        description="Testing aid: force the mock provider's result. "
        "Omitted = random, using PAYMENT_MOCK_SUCCESS_RATE.",
    )


class PaymentStarted(BaseModel):
    payment_id: str
    status: Literal["pending", "succeeded", "failed"]
    amount: int
    pay_url: str | None = Field(description="Mock provider page (for the front end).")


class PaymentCallback(BaseModel):
    payment_id: str
    order_id: int
    status: Literal["succeeded", "failed"]
    amount: int
