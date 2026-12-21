import unittest

from tinyledger.refunds import RefundError, issue_refund, preview_refund, refundable_balance
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore
from tests.helpers import DAY


class RefundTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def refund(self, amount=100, key="key", **kwargs):
        return issue_refund(self.store, "inv_001", amount, "credit", key,
                            clock=lambda: DAY, **kwargs)

    def test_partial_and_remaining_balance(self):
        record = self.refund(600)
        self.assertEqual(record["created_on"], DAY.isoformat())
        self.assertEqual(refundable_balance(self.store, "inv_001"), 3000)
        self.refund(3000, "second")
        self.assertEqual(refundable_balance(self.store, "inv_001"), 0)

    def test_idempotent_replay_preserves_original_result(self):
        first = self.refund()
        second = self.refund()
        self.assertEqual(first, second)
        self.assertEqual(self.store.refund_total("inv_001"), 100)

    def test_key_conflict_does_not_change_balance(self):
        self.refund()
        with self.assertRaises(RefundError):
            self.refund(200)
        self.assertEqual(self.store.refund_total("inv_001"), 100)

    def test_overdraw_and_unpaid_rejected(self):
        with self.assertRaises(RefundError):
            self.refund(3601)
        with self.assertRaises(RefundError):
            issue_refund(self.store, "inv_002", 1, "credit", "open", lambda: DAY)
        self.assertEqual(self.store.refund_total("inv_001"), 0)

    def test_preview_does_not_change_ledger(self):
        result = preview_refund(self.store, "inv_001", 100)
        self.assertEqual(result["remaining"], 3500)
        self.assertTrue(result["allowed"])
        self.assertEqual(self.store.refund_total("inv_001"), 0)
