"""Read-only reporting. Dates are supplied so month-end reports are replayable."""

from datetime import date
from typing import Any

from .storage import LedgerStore

AGING_BUCKETS = ("current", "1-30", "31-60", "61-90", "90+")


def aging_bucket(due_on: date, as_of: date) -> str:
    days = (as_of - due_on).days
    if days <= 0:
        return "current"
    if days <= 30:
        return "1-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def invoice_rows(
    store: LedgerStore,
    customer_id: str | None = None,
    status: str | None = None,
    include_void: bool = False,
) -> list[dict[str, Any]]:
    result = []
    for invoice in store.list_invoices(customer_id=customer_id, status=status):
        if invoice.status == "void" and not include_void:
            continue
        account = store.get_account(invoice.customer_id)
        refunded = store.refund_total(invoice.invoice_id)
        row = invoice.to_dict(include_items=False)
        row["customer_name"] = account.name
        row["refunded"] = refunded
        row["net_total"] = invoice.total - refunded
        result.append(row)
    return result


def revenue_summary(store: LedgerStore) -> list[dict[str, Any]]:
    totals: dict[str, dict[str, Any]] = {}
    for row in invoice_rows(store, status="paid"):
        currency = row["currency"]
        if currency not in totals:
            totals[currency] = {
                "currency": currency, "invoices": 0,
                "gross": 0, "refunded": 0, "net": 0,
            }
        group = totals[currency]
        group["invoices"] += 1
        group["gross"] += row["total"]
        group["refunded"] += row["refunded"]
        group["net"] += row["net_total"]
    return [totals[currency] for currency in sorted(totals)]


def aging_report(store: LedgerStore, as_of: date) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for invoice in store.list_invoices(status="open"):
        key = (invoice.customer_id, invoice.currency)
        if key not in groups:
            account = store.get_account(invoice.customer_id)
            groups[key] = {
                "customer_id": invoice.customer_id,
                "customer_name": account.name,
                "currency": invoice.currency,
                "buckets": dict.fromkeys(AGING_BUCKETS, 0),
                "total": 0,
            }
        group = groups[key]
        bucket = aging_bucket(invoice.due_on, as_of)
        group["buckets"][bucket] += invoice.total
        group["total"] += invoice.total
    return [groups[key] for key in sorted(groups)]


def customer_statement(store: LedgerStore, customer_id: str) -> dict[str, Any]:
    account = store.get_account(customer_id)
    rows = invoice_rows(store, customer_id=customer_id)
    return {
        "account": account.to_dict(),
        "invoices": rows,
        "open_balance": sum(row["total"] for row in rows if row["status"] == "open"),
        "paid_total": sum(row["net_total"] for row in rows if row["status"] == "paid"),
    }
