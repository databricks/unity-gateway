`tests/test_api.py::InvoiceApiTests.test_exact_multiple_has_no_extra_page` is
failing. Find the root cause and fix it in the source.

Keep the existing pagination API and response shape. Empty collections should
have zero pages; requests beyond the last page should return an empty list
without changing the collection's page count. Don't modify tests. Run the
project's test suite to check the fix.
