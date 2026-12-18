import unittest
from datetime import date
from tinyledger.storage import LedgerStore
from tinyledger.seed import seed_demo
from tinyledger.refunds import issue_refund
from tinyledger.reports import revenue_summary, customer_statement


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def refund(self, amount, key):
        return issue_refund(self.store, "inv_001", amount, "credit", key, lambda: date(2025, 2, 1))

    def test_refunds(self):
        for amount, key, net in [(350, "a", 3250), (10, "b", 3240), (3240, "c", 0)]:
            self.refund(amount, key)
            self.assertEqual(
                revenue_summary(self.store),
                [dict(currency="USD", gross=3600, net=net, invoices=1, refunded=3600 - net)],
            )
            st = customer_statement(self.store, "cust_acorn")
            self.assertEqual((st["open_balance"], st["paid_total"]), (3000, net))
