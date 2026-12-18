"""Refund validation and idempotency over the ledger repository."""

import hashlib
from collections.abc import Callable
from datetime import date

from .money import require_minor_units
from .storage import LedgerStore


class RefundError(ValueError):
    """The requested refund conflicts with the invoice or a previous request."""


def refundable_balance(store: LedgerStore, invoice_id: str) -> int:
    invoice = store.get_invoice(invoice_id)
    if invoice.status != "paid":
        return 0
    return max(0, invoice.total - store.refund_total(invoice_id))


def issue_refund(
    store: LedgerStore,
    invoice_id: str,
    amount: int,
    reason: str,
    idempotency_key: str,
    clock: Callable[[], date],
) -> dict:
    require_minor_units(amount)
    if amount <= 0:
        raise RefundError("refund amount must be positive")
    reason = reason.strip()
    if not reason:
        raise RefundError("refund reason is required")
    if not idempotency_key.strip():
        raise RefundError("idempotency key is required")
    with store.refund_transaction():
        previous = store.refund_by_key(idempotency_key)
        if previous is not None:
            if (
                previous["invoice_id"] != invoice_id
                or previous["amount"] != amount
                or previous["reason"] != reason
            ):
                raise RefundError("idempotency key already used for another request")
            return previous
        invoice = store.get_invoice(invoice_id)
        if invoice.status != "paid":
            raise RefundError("only paid invoices can be refunded")
        if amount > refundable_balance(store, invoice_id):
            raise RefundError("refund exceeds remaining balance")
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
        record = {
            "refund_id": "ref_" + digest,
            "invoice_id": invoice_id,
            "amount": amount,
            "reason": reason,
            "created_on": clock().isoformat(),
            "idempotency_key": idempotency_key,
        }
        store.record_refund(record)
        return record


def preview_refund(store: LedgerStore, invoice_id: str, amount: int) -> dict:
    require_minor_units(amount)
    balance = refundable_balance(store, invoice_id)
    allowed = 0 < amount <= balance
    return {
        "invoice_id": invoice_id,
        "requested": amount,
        "available": balance,
        "allowed": allowed,
        "remaining": balance - amount if allowed else balance,
    }
