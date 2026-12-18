import unittest
from tinyledger.money import multiply_ratio
from tinyledger.discounts import Coupon, discount_amount
from datetime import date


class RoundTests(unittest.TestCase):
    def test_ratios(self):
        for n in (1, 3, 5, 10**28 + 1):
            for sign in (-1, 1):
                self.assertEqual(multiply_ratio(n, sign, 2), sign * ((n + 1) // 2))
        self.assertEqual(multiply_ratio(49, 1, 100), 0)
        self.assertEqual(
            discount_amount(Coupon("x", percent_basis_points=5000), 5, "c", date(2025, 1, 1)), 3
        )
