import sqlite3
import tempfile
import unittest
from pathlib import Path

from tinyledger.models import Account
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore
from tests.helpers import invoice


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def test_round_trip_and_stable_order(self):
        record = invoice()
        self.store.add_invoice(record)
        self.assertEqual(self.store.get_invoice(record.invoice_id), record)
        self.assertEqual([row.invoice_id for row in self.store.list_invoices()],
                         ["inv_001", "inv_test", "inv_002", "inv_003"])

    def test_filters_compose_and_do_not_interpolate_sql(self):
        rows = self.store.list_invoices("cust_acorn", "open")
        self.assertEqual([row.invoice_id for row in rows], ["inv_002"])
        self.assertEqual(self.store.list_invoices("' OR 1=1 --"), [])

    def test_foreign_account_and_currency_checks(self):
        with self.assertRaises(KeyError):
            self.store.add_invoice(invoice(customer_id="missing"))
        self.store.add_account(Account("eur", "Euro customer", "EUR"))
        with self.assertRaises(ValueError):
            self.store.add_invoice(invoice(customer_id="eur"))

    def test_duplicate_invoice_does_not_replace_line_items(self):
        record = self.store.get_invoice("inv_001")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_invoice(record)
        self.assertEqual(self.store.get_invoice("inv_001"), record)

    def test_status_update_is_validated(self):
        with self.assertRaises(ValueError):
            self.store.change_status("inv_002", "lost")
        self.assertEqual(self.store.get_invoice("inv_002").status, "open")
        self.assertEqual(self.store.change_status("inv_002", "paid").status, "paid")

    def test_disk_ledger_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.db"
            with LedgerStore(path) as store:
                seed_demo(store)
            with LedgerStore(path) as reopened:
                self.assertEqual(reopened.get_invoice("inv_001").total, 3600)
