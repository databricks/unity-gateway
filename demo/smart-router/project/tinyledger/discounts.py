"""Coupon eligibility and application before invoice tax is calculated."""

from dataclasses import dataclass
from datetime import date

from .money import allocate, multiply_ratio, require_minor_units


@dataclass(frozen=True)
class Coupon:
    code: str
    percent_basis_points: int = 0
    fixed_minor: int = 0
    minimum_subtotal: int = 0
    maximum_discount: int | None = None
    expires_on: date | None = None
    customer_id: str | None = None

    def __post_init__(self) -> None:
        if not self.code.strip():
            raise ValueError("coupon code is required")
        for value in (
            self.percent_basis_points, self.fixed_minor, self.minimum_subtotal
        ):
            require_minor_units(value)
            if value < 0:
                raise ValueError("coupon values must be non-negative")
        if self.percent_basis_points > 10000:
            raise ValueError("percentage cannot exceed 100 percent")
        if bool(self.percent_basis_points) == bool(self.fixed_minor):
            raise ValueError("specify exactly one discount method")
        if self.maximum_discount is not None:
            require_minor_units(self.maximum_discount)
            if self.maximum_discount < 0:
                raise ValueError("maximum_discount must be non-negative")

    def eligible(self, subtotal: int, customer_id: str, as_of: date) -> bool:
        if subtotal < self.minimum_subtotal:
            return False
        if self.expires_on is not None and as_of > self.expires_on:
            return False
        return self.customer_id is None or self.customer_id == customer_id


def discount_amount(
    coupon: Coupon, subtotal: int, customer_id: str, as_of: date
) -> int:
    require_minor_units(subtotal)
    if subtotal < 0:
        raise ValueError("subtotal must be non-negative")
    if not coupon.eligible(subtotal, customer_id, as_of):
        return 0
    if coupon.percent_basis_points:
        amount = multiply_ratio(subtotal, coupon.percent_basis_points, 10000)
    else:
        amount = coupon.fixed_minor
    if coupon.maximum_discount is not None:
        amount = min(amount, coupon.maximum_discount)
    return min(amount, subtotal)


def distribute_discount(discount: int, subtotals: list[int]) -> list[int]:
    require_minor_units(discount)
    for subtotal in subtotals:
        require_minor_units(subtotal)
    if any(subtotal < 0 for subtotal in subtotals):
        raise ValueError("subtotals must be non-negative")
    if discount < 0 or discount > sum(subtotals):
        raise ValueError("discount must fit within the subtotal")
    if not subtotals:
        return []
    if sum(subtotals) == 0:
        return [0] * len(subtotals)
    return allocate(discount, subtotals)
