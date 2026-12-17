import unittest
from datetime import date
from tinyledger.storage import LedgerStore
from tinyledger.seed import seed_demo
from tinyledger.refunds import issue_refund
from tinyledger.reports import customer_statement


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def refund(self, amount, key):
        return issue_refund(self.store, "inv_001", amount, "credit", key, lambda: date(2025, 2, 1))

    def test_statement(self):
        import io, json, tempfile, contextlib
        from pathlib import Path
        from tinyledger.cli import main

        def run(args, status=0):
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(main(args), status)
            if status:
                self.assertTrue(err.getvalue())
                self.assertFalse(out.getvalue())
            else:
                return json.loads(out.getvalue())

        args = ["statement", "cust_acorn"]
        self.assertEqual(run(args), customer_statement(self.store, "cust_acorn"))
        run(["statement", "unknown"], 1)
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "ledger.sqlite")
            with LedgerStore(db) as store:
                seed_demo(store)
                issue_refund(store, "inv_001", 100, "credit", "r1", lambda: date(2025, 3, 2))
            data = run(["--database", db] + args + ["--through", "2025-01-01"])
            self.assertEqual([i["invoice_id"] for i in data["invoices"]], ["inv_001"])
            self.assertEqual((data["open_balance"], data["paid_total"]), (0, 3500))
