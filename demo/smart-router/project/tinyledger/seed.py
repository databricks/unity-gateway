"""Small built-in dataset for offline CLI examples; never seeds a disk ledger."""

from datetime import date

from .models import Account, Invoice, LineItem
from .storage import LedgerStore


def seed_demo(store: LedgerStore) -> None:
    store.add_account(Account("cust_acorn", "Acorn Studio"))
    store.add_account(Account("cust_birch", "Birch Works"))
    store.add_invoice(Invoice(
        "inv_001", "cust_acorn", date(2025, 1, 1), date(2025, 1, 31),
        status="paid", items=(LineItem("Workspace seats", 3, 1200),),
    ))
    store.add_invoice(Invoice(
        "inv_002", "cust_acorn", date(2025, 2, 1), date(2025, 3, 3),
        status="open", items=(LineItem("Workspace seats", 3, 1200),),
        discount_minor=600,
    ))
    store.add_invoice(Invoice(
        "inv_003", "cust_birch", date(2025, 2, 15), date(2025, 3, 17),
        status="open", items=(LineItem("Support plan", 1, 2500),),
        tax_minor=250,
    ))
