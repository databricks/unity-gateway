import unittest
from datetime import date, timedelta

from tinyledger.reports import aging_bucket, aging_report, customer_statement, revenue_summary
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore
from tests.helpers import DAY


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def test_aging_boundaries(self):
        for days, expected in [(0, "current"), (1, "1-30"), (30, "1-30"),
                               (31, "31-60"), (60, "31-60"), (61, "61-90"),
                               (90, "61-90"), (91, "90+")]:
            with self.subTest(days=days):
                self.assertEqual(aging_bucket(DAY - timedelta(days=days), DAY), expected)

    def test_aging_groups_only_open_invoices(self):
        report = aging_report(self.store, date(2025, 4, 1))
        self.assertEqual(sum(row["total"] for row in report), 5750)
        self.assertEqual(report[0]["buckets"]["1-30"], 3000)

    def test_revenue_is_paid_only(self):
        self.assertEqual(revenue_summary(self.store), [
            {"currency": "USD", "invoices": 1, "gross": 3600, "refunded": 0, "net": 3600}
        ])

    def test_statement_respects_voids(self):
        self.store.change_status("inv_002", "void")
        statement = customer_statement(self.store, "cust_acorn")
        self.assertEqual(statement["open_balance"], 0)
        self.assertEqual(len(statement["invoices"]), 1)
