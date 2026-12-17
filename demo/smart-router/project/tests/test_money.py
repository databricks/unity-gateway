import unittest
from decimal import Decimal

from tinyledger.money import Money, allocate, format_minor, multiply_ratio, to_minor


class MoneyTests(unittest.TestCase):
    def test_half_up_on_both_sides_of_zero(self):
        for text, expected in [("1.005", 101), ("-1.005", -101), ("0.004", 0)]:
            self.assertEqual(to_minor(text), expected)
        self.assertEqual(to_minor(Decimal("12.25")), 1225)

    def test_currency_scales(self):
        self.assertEqual(to_minor("1.2345", "KWD"), 1235)
        self.assertEqual(to_minor("1.5", "JPY"), 2)
        self.assertEqual(format_minor(-2), "-0.02")
        self.assertEqual(format_minor(2000, "KWD"), "2.000")

    def test_no_float_or_nonfinite_inputs(self):
        with self.assertRaises(TypeError):
            to_minor(1.01)
        for text in ["NaN", "Infinity", "oops"]:
            with self.assertRaises(ValueError):
                to_minor(text)

    def test_ratio_rounding(self):
        self.assertEqual(multiply_ratio(101, 1, 2), 51)
        self.assertEqual(multiply_ratio(-101, 1, 2), -51)
        with self.assertRaises(ValueError):
            multiply_ratio(100, 1, 0)

    def test_allocation_preserves_minor_units_with_stable_ties(self):
        self.assertEqual(allocate(5, [1, 1, 1]), [2, 2, 1])
        self.assertEqual(allocate(-5, [1, 1, 1]), [-2, -2, -1])
        self.assertEqual(allocate(10, [0, 3, 1]), [0, 8, 2])
        for amount in range(-20, 21):
            self.assertEqual(sum(allocate(amount, [2, 7, 3])), amount)

    def test_allocation_invalid_weights(self):
        for weights in [[], [0, 0], [-1, 2]]:
            with self.assertRaises(ValueError):
                allocate(10, weights)

    def test_money_operations_and_currency_guard(self):
        self.assertEqual((Money(250) + Money(100)).display(), "USD 3.50")
        self.assertEqual((Money(250) - Money(100)).minor, 150)
        self.assertEqual([part.minor for part in Money(5).split([1, 1])], [3, 2])
        with self.assertRaises(ValueError):
            Money(1) + Money(1, "EUR")
        with self.assertRaises(TypeError):
            Money(True)
