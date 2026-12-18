"""Domain records; monetary fields are always integer minor units."""

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .money import currency_digits, require_minor_units

INVOICE_STATUSES = frozenset({"draft", "open", "paid", "void"})


def require_identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must not be empty")


@dataclass(frozen=True)
class Account:
    customer_id: str
    name: str
    currency: str = "USD"
    email: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.customer_id, "customer_id")
        require_identifier(self.name, "name")
        currency_digits(self.currency)

    def to_dict(self) -> dict[str, Any]:
        return {
            "customer_id": self.customer_id,
            "name": self.name,
            "currency": self.currency,
            "email": self.email,
        }


@dataclass(frozen=True)
class LineItem:
    description: str
    quantity: int
    unit_price: int

    def __post_init__(self) -> None:
        require_identifier(self.description, "description")
        require_minor_units(self.quantity)
        require_minor_units(self.unit_price)
        if self.quantity <= 0:
            raise ValueError("quantity must be positive")
        if self.unit_price < 0:
            raise ValueError("unit_price must be non-negative")

    @property
    def subtotal(self) -> int:
        return self.quantity * self.unit_price

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "quantity": self.quantity,
            "unit_price": self.unit_price,
            "subtotal": self.subtotal,
        }


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    customer_id: str
    issued_on: date
    due_on: date
    currency: str = "USD"
    status: str = "draft"
    items: tuple[LineItem, ...] = field(default_factory=tuple)
    discount_minor: int = 0
    tax_minor: int = 0

    def __post_init__(self) -> None:
        require_identifier(self.invoice_id, "invoice_id")
        require_identifier(self.customer_id, "customer_id")
        currency_digits(self.currency)
        if self.status not in INVOICE_STATUSES:
            raise ValueError(f"invalid invoice status: {self.status}")
        if self.due_on < self.issued_on:
            raise ValueError("due date precedes issue date")
        require_minor_units(self.discount_minor)
        require_minor_units(self.tax_minor)
        if self.discount_minor < 0 or self.tax_minor < 0:
            raise ValueError("discount and tax must be non-negative")
        if self.discount_minor > self.subtotal:
            raise ValueError("discount exceeds subtotal")

    @property
    def subtotal(self) -> int:
        return sum(item.subtotal for item in self.items)

    @property
    def total(self) -> int:
        return self.subtotal - self.discount_minor + self.tax_minor

    def is_overdue(self, as_of: date) -> bool:
        return self.status == "open" and self.due_on < as_of

    def to_dict(self, include_items: bool = True) -> dict[str, Any]:
        record = {
            "invoice_id": self.invoice_id,
            "customer_id": self.customer_id,
            "issued_on": self.issued_on.isoformat(),
            "due_on": self.due_on.isoformat(),
            "currency": self.currency,
            "status": self.status,
            "subtotal": self.subtotal,
            "discount_minor": self.discount_minor,
            "tax_minor": self.tax_minor,
            "total": self.total,
        }
        if include_items:
            record["items"] = [item.to_dict() for item in self.items]
        return record
