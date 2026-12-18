import unittest

from tinyledger.api import list_invoices_handler
from tinyledger.pagination import PageRequest, paginate
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore


class PaginationBoundaryTests(unittest.TestCase):
    def test_page_counts_and_contents(self):
        for count in (0, 1, 2, 3, 4, 5, 6, 19, 20, 21, 99, 100, 101, 200):
            for size in (1, 2, 3, 20, 100):
                expected_pages = len(range(0, count, size))
                for number in (1, 2, max(1, expected_pages), expected_pages + 2):
                    with self.subTest(count=count, size=size, number=number):
                        records = list(range(count))
                        page = paginate(records, PageRequest(number, size))
                        self.assertEqual(page.total_pages, expected_pages)
                        self.assertEqual(page.total_records, count)
                        self.assertEqual(page.items,
                                         tuple(records[(number - 1) * size:number * size]))
                        self.assertEqual(page.has_next, number < expected_pages)
                        self.assertEqual(page.metadata()["total_pages"], expected_pages)

    def test_invalid_requests_remain_invalid(self):
        for number, size in ((0, 1), (-1, 2), (1, 0), (1, 101), (True, 2)):
            with self.subTest(number=number, size=size), self.assertRaises(ValueError):
                PageRequest(number, size)

    def test_api_empty_filtered_and_out_of_range_pages(self):
        with LedgerStore() as store:
            seed_demo(store)
            cases = [
                ({"page_size": "1", "page": "3"}, 3, 3, 1),
                ({"page_size": "3", "page": "2"}, 3, 1, 0),
                ({"page_size": "2", "status": "open"}, 2, 1, 2),
                ({"customer_id": "missing", "page_size": "2"}, 0, 0, 0),
            ]
            for query, total, pages, length in cases:
                with self.subTest(query=query):
                    response = list_invoices_handler(store, query)
                    self.assertEqual(response["status"], 200)
                    self.assertEqual(response["pagination"]["total_records"], total)
                    self.assertEqual(response["pagination"]["total_pages"], pages)
                    self.assertEqual(len(response["data"]), length)
                    self.assertFalse(response["pagination"]["has_next"])
