import unittest

from tinyledger.api import (
    aging_handler, get_invoice_handler, list_invoices_handler, refund_handler,
    statement_handler,
)
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore
from tests.helpers import DAY


class InvoiceApiTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)

    def test_exact_multiple_has_no_extra_page(self):
        response = list_invoices_handler(self.store, {"page": "1", "page_size": "3"})
        self.assertEqual(response["status"], 200)
        self.assertEqual(len(response["data"]), 3)
        self.assertEqual(response["pagination"]["total_pages"], 1)
        self.assertFalse(response["pagination"]["has_next"])

    def test_last_partial_page(self):
        response = list_invoices_handler(self.store, {"page": "2", "page_size": "2"})
        self.assertEqual([row["invoice_id"] for row in response["data"]], ["inv_003"])
        self.assertEqual(response["pagination"]["total_records"], 3)
        self.assertFalse(response["pagination"]["has_next"])

    def test_filter_before_paginating(self):
        response = list_invoices_handler(self.store, {"status": "open", "page_size": "1"})
        self.assertEqual(response["data"][0]["invoice_id"], "inv_002")
        self.assertEqual(response["pagination"]["total_records"], 2)

    def test_bad_queries_are_client_errors(self):
        for query in [{"page": "0"}, {"page_size": "101"}, {"page": "abc"},
                      {"status": "unknown"}]:
            with self.subTest(query=query):
                response = list_invoices_handler(self.store, query)
                self.assertEqual(response["status"], 400)
                self.assertEqual(response["error"]["code"], "invalid_query")

    def test_invoice_lookup_does_not_expose_internal_error(self):
        self.assertEqual(get_invoice_handler(self.store, "inv_001")["data"]["total"], 3600)
        self.assertEqual(get_invoice_handler(self.store, "missing")["status"], 404)

    def test_statement_and_aging(self):
        self.assertEqual(statement_handler(self.store, "missing")["status"], 404)
        statement = statement_handler(self.store, "cust_acorn")["data"]
        self.assertEqual(statement["open_balance"], 3000)
        self.assertEqual(aging_handler(self.store, "yesterday")["status"], 400)
        self.assertEqual(len(aging_handler(self.store, DAY.isoformat())["data"]), 2)

    def test_refund_validation_and_success(self):
        self.assertEqual(refund_handler(self.store, {}, lambda: DAY)["status"], 400)
        body = {"invoice_id": "inv_001", "amount": 100, "reason": "credit",
                "idempotency_key": "api-test"}
        result = refund_handler(self.store, body, lambda: DAY)
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["data"]["amount"], 100)
        body["amount"] = "100"
        self.assertEqual(refund_handler(self.store, body, lambda: DAY)["status"], 400)
