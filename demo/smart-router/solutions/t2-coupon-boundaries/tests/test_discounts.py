from datetime import date, timedelta
import unittest
from tinyledger.discounts import Coupon, discount_amount


class CouponTests(unittest.TestCase):
    def test_inclusive(self):
        day = date(2026, 2, 28)
        coupon = Coupon(
            "SPRING",
            fixed_minor=110,
            minimum_subtotal=100,
            maximum_discount=90,
            expires_on=day,
            customer_id="sam",
        )
        for total, customer, offset, want in [
            (100, "sam", 0, 90),
            (99, "sam", 0, 0),
            (101, "sam", 1, 0),
            (110, "kim", -1, 0),
            (100, "sam", -1, 90),
        ]:
            self.assertEqual(
                discount_amount(coupon, total, customer, day + timedelta(days=offset)), want
            )
