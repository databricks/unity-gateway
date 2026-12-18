Add tinyledger statement CUSTOMER_ID [--through YYYY-MM-DD]. Emit JSON matching
reports.customer_statement. Limit invoices by inclusive issue date if provided
and recompute both balances for the matching invoices, keeping all recorded refunds.
Support persistent and in-memory databases. Unknown customers return 1 and print
an error only to stderr. Preserve the library API.
Add regression tests and run the project suite.
