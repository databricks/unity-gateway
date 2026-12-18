import unittest
from datetime import date

from tinyledger.models import Account, LineItem
from tests.helpers import DAY, invoice


class ModelTests(unittest.TestCase):
    def test_invoice_total_and_serialization(self):
        record = invoice(discount_minor=100, tax_minor=50)
        self.assertEqual(record.total, 950)
        self.assertEqual(record.to_dict()["items"][0]["subtotal"], 1000)
        self.assertNotIn("items", record.to_dict(include_items=False))

    def test_overdue_only_for_open_and_past_due(self):
        self.assertTrue(invoice(status="open").is_overdue(DAY))
        self.assertFalse(invoice(status="paid").is_overdue(DAY))
        self.assertFalse(invoice(status="open").is_overdue(date(2025, 1, 31)))

    def test_invalid_invoice_values(self):
        for overrides in [{"status": "lost"}, {"discount_minor": 1001},
                          {"tax_minor": -1}, {"due_on": date(2024, 1, 1)}]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                invoice(**overrides)

    def test_invalid_account_and_line_values(self):
        with self.assertRaises(ValueError):
            Account("", "Acorn")
        with self.assertRaises(ValueError):
            LineItem("Seats", 0, 100)
        with self.assertRaises(TypeError):
            LineItem("Seats", 1, 2.5)
