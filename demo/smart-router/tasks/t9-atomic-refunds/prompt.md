Implement refunds.issue_batch(store, requests, clock). Each request is a dict
with invoice_id, amount, reason and idempotency_key. Return the same records as
issue_refund in input order. Replays must be safe even across SQLite connections.
Reject conflicting keys and cumulative overdrafts with RefundError. On any failure
roll back the whole batch without touching earlier committed refunds. Keep the
single-refund API and support empty batches.
Add regression tests and run the project suite.
