"""Transport-neutral handlers returning JSON-compatible response dictionaries."""

from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from .models import INVOICE_STATUSES
from .pagination import PageRequest, paginate
from .refunds import RefundError, issue_refund
from .reports import aging_report, customer_statement
from .storage import LedgerStore


def error_response(status: int, code: str, message: str) -> dict[str, Any]:
    return {"status": status, "error": {"code": code, "message": message}}


def _page_integer(query: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(query.get(name, str(default)))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def list_invoices_handler(
    store: LedgerStore, query: Mapping[str, str]
) -> dict[str, Any]:
    try:
        request = PageRequest(
            _page_integer(query, "page", 1),
            _page_integer(query, "page_size", 20),
        )
        status = query.get("status")
        if status is not None and status not in INVOICE_STATUSES:
            raise ValueError("invalid status filter")
        invoices = store.list_invoices(query.get("customer_id"), status)
        page = paginate(invoices, request)
    except ValueError as exc:
        return error_response(400, "invalid_query", str(exc))
    return {
        "status": 200,
        "data": [invoice.to_dict() for invoice in page.items],
        "pagination": page.metadata(),
    }


def get_invoice_handler(store: LedgerStore, invoice_id: str) -> dict[str, Any]:
    try:
        invoice = store.get_invoice(invoice_id)
    except KeyError:
        return error_response(404, "not_found", "invoice not found")
    return {"status": 200, "data": invoice.to_dict()}


def statement_handler(store: LedgerStore, customer_id: str) -> dict[str, Any]:
    try:
        statement = customer_statement(store, customer_id)
    except KeyError:
        return error_response(404, "not_found", "account not found")
    return {"status": 200, "data": statement}


def aging_handler(store: LedgerStore, as_of: str) -> dict[str, Any]:
    try:
        report_date = date.fromisoformat(as_of)
    except (TypeError, ValueError):
        return error_response(400, "invalid_date", "as_of must use YYYY-MM-DD")
    return {"status": 200, "as_of": as_of, "data": aging_report(store, report_date)}


def refund_handler(
    store: LedgerStore, body: Mapping[str, Any], clock: Callable[[], date]
) -> dict[str, Any]:
    required = ("invoice_id", "amount", "reason", "idempotency_key")
    missing = [key for key in required if key not in body]
    if missing:
        return error_response(400, "missing_field", ", ".join(missing))
    if not all(isinstance(body[key], str) for key in required if key != "amount"):
        return error_response(400, "invalid_refund", "identifiers and reason must be strings")
    try:
        record = issue_refund(
            store, body["invoice_id"], body["amount"], body["reason"],
            body["idempotency_key"], clock,
        )
    except KeyError:
        return error_response(404, "not_found", "invoice not found")
    except (RefundError, TypeError) as exc:
        return error_response(400, "invalid_refund", str(exc))
    return {"status": 200, "data": record}
