import unittest
from datetime import date
from tinyledger.storage import LedgerStore
from tinyledger.seed import seed_demo
from tinyledger.refunds import issue_refund


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def refund(self, amount, key):
        return issue_refund(self.store, "inv_001", amount, "credit", key, lambda: date(2025, 2, 1))

    def test_atomic(self):
        from tinyledger.refunds import issue_batch, RefundError

        self.refund(100, "existing")

        def batch(*values):
            return issue_batch(
                self.store,
                [
                    dict(invoice_id="inv_001", amount=n, reason="credit", idempotency_key=k)
                    for n, k in values
                ],
                lambda: date(2025, 1, 10),
            )

        self.assertEqual(batch(), [])
        for bad in [[(2000, "x"), (1600, "y")], [(1, "same"), (2, "same")]]:
            with self.assertRaises(RefundError):
                batch(*bad)
            self.assertEqual(self.store.refund_total("inv_001"), 100)
        records = batch((2000, "x"), (1000, "y"), (2000, "x"))
        self.assertEqual(records[:2], batch((2000, "x"), (1000, "y")))
        self.assertEqual(records[0], records[2])
        self.assertEqual(self.store.refund_total("inv_001"), 3100)
