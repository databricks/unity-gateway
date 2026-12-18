"""Shared, deterministic domain fixtures."""

from datetime import date

from tinyledger.models import Invoice, LineItem

DAY = date(2025, 4, 1)


def invoice(invoice_id="inv_test", customer_id="cust_acorn", **overrides):
    fields = {
        "invoice_id": invoice_id, "customer_id": customer_id,
        "issued_on": date(2025, 1, 1), "due_on": date(2025, 1, 31),
        "status": "paid", "items": (LineItem("Service", 2, 500),),
    }
    fields.update(overrides)
    return Invoice(**fields)
