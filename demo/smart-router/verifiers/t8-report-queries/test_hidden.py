import unittest
from datetime import date
from tinyledger.storage import LedgerStore
from tinyledger.seed import seed_demo
from tinyledger.refunds import issue_refund
from tinyledger.reports import invoice_rows


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def refund(self, amount, key):
        return issue_refund(self.store, "inv_001", amount, "credit", key, lambda: date(2025, 2, 1))

    def test_batched(self):
        from dataclasses import replace
        from tinyledger.models import LineItem

        invoice = self.store.get_invoice("inv_001")
        for n in range(97):
            self.store.add_invoice(
                replace(
                    invoice,
                    invoice_id=f"rep{n:03d}",
                    items=invoice.items + (LineItem("Fee", 2, 50),),
                )
            )
        self.refund(71, "r1")
        self.refund(35, "r2")
        for i in range(2):
            issue_refund(self.store, "rep000", 15, "credit", str(i), date.today)
        events = []
        self.store.connection.set_trace_callback(events.append)
        rows = invoice_rows(self.store)
        self.store.connection.set_trace_callback(None)
        self.assertLessEqual(len(events), 5)
        self.assertEqual(len(rows), 100)
        self.assertEqual([row["net_total"] for row in rows[:3]], [3494, 3670, 3700])
        self.assertEqual(rows[1]["customer_name"], "Acorn Studio")
        self.assertEqual(invoice_rows(self.store, "cust_birch", "open"), [rows[-1]])
