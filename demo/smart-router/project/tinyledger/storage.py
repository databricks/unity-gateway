"""SQLite repository with explicit transaction boundaries and stable ordering."""

import sqlite3
from dataclasses import replace
from datetime import date
from pathlib import Path

from .models import Account, Invoice, LineItem

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS accounts (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    currency TEXT NOT NULL,
    email TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    invoice_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES accounts(customer_id),
    issued_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    discount_minor INTEGER NOT NULL,
    tax_minor INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS line_items (
    invoice_id TEXT NOT NULL REFERENCES invoices(invoice_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    description TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price INTEGER NOT NULL,
    PRIMARY KEY (invoice_id, position)
);
CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL REFERENCES invoices(invoice_id),
    amount INTEGER NOT NULL CHECK(amount > 0),
    reason TEXT NOT NULL,
    created_on TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE
);
"""


class LedgerStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.connection = sqlite3.connect(str(path))
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA)
        self.query_count = 0

    def __enter__(self) -> "LedgerStore":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def _read(self, sql: str, parameters: tuple = ()) -> list[sqlite3.Row]:
        self.query_count += 1
        return self.connection.execute(sql, parameters).fetchall()

    def add_account(self, account: Account) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO accounts VALUES (?, ?, ?, ?)",
                (account.customer_id, account.name, account.currency, account.email),
            )

    def get_account(self, customer_id: str) -> Account:
        rows = self._read(
            "SELECT * FROM accounts WHERE customer_id = ?", (customer_id,)
        )
        if not rows:
            raise KeyError(f"unknown account: {customer_id}")
        row = rows[0]
        return Account(row["customer_id"], row["name"], row["currency"], row["email"])

    def list_accounts(self) -> list[Account]:
        return [
            Account(row["customer_id"], row["name"], row["currency"], row["email"])
            for row in self._read("SELECT * FROM accounts ORDER BY customer_id")
        ]

    def add_invoice(self, invoice: Invoice) -> None:
        account = self.get_account(invoice.customer_id)
        if account.currency != invoice.currency:
            raise ValueError("invoice currency differs from account currency")
        with self.connection:
            self.connection.execute(
                "INSERT INTO invoices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    invoice.invoice_id, invoice.customer_id,
                    invoice.issued_on.isoformat(), invoice.due_on.isoformat(),
                    invoice.currency, invoice.status,
                    invoice.discount_minor, invoice.tax_minor,
                ),
            )
            self.connection.executemany(
                "INSERT INTO line_items VALUES (?, ?, ?, ?, ?)",
                [
                    (invoice.invoice_id, position, item.description,
                     item.quantity, item.unit_price)
                    for position, item in enumerate(invoice.items)
                ],
            )

    def _invoice_from_row(self, row: sqlite3.Row) -> Invoice:
        items = self._read(
            "SELECT * FROM line_items WHERE invoice_id = ? ORDER BY position",
            (row["invoice_id"],),
        )
        return Invoice(
            invoice_id=row["invoice_id"],
            customer_id=row["customer_id"],
            issued_on=date.fromisoformat(row["issued_on"]),
            due_on=date.fromisoformat(row["due_on"]),
            currency=row["currency"],
            status=row["status"],
            discount_minor=row["discount_minor"],
            tax_minor=row["tax_minor"],
            items=tuple(
                LineItem(item["description"], item["quantity"], item["unit_price"])
                for item in items
            ),
        )

    def get_invoice(self, invoice_id: str) -> Invoice:
        rows = self._read(
            "SELECT * FROM invoices WHERE invoice_id = ?", (invoice_id,)
        )
        if not rows:
            raise KeyError(f"unknown invoice: {invoice_id}")
        return self._invoice_from_row(rows[0])

    def list_invoices(
        self, customer_id: str | None = None, status: str | None = None
    ) -> list[Invoice]:
        clauses = []
        parameters = []
        if customer_id is not None:
            clauses.append("customer_id = ?")
            parameters.append(customer_id)
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._read(
            "SELECT * FROM invoices" + where + " ORDER BY issued_on, invoice_id",
            tuple(parameters),
        )
        return [self._invoice_from_row(row) for row in rows]

    def change_status(self, invoice_id: str, status: str) -> Invoice:
        invoice = replace(self.get_invoice(invoice_id), status=status)
        with self.connection:
            self.connection.execute(
                "UPDATE invoices SET status = ? WHERE invoice_id = ?",
                (status, invoice_id),
            )
        return invoice

    def refund_total(self, invoice_id: str) -> int:
        rows = self._read(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM refunds WHERE invoice_id = ?",
            (invoice_id,),
        )
        return rows[0]["total"]

    def refund_by_key(self, key: str) -> dict | None:
        rows = self._read("SELECT * FROM refunds WHERE idempotency_key = ?", (key,))
        return dict(rows[0]) if rows else None

    def record_refund(self, record: dict) -> None:
        self.connection.execute(
            "INSERT INTO refunds VALUES (?, ?, ?, ?, ?, ?)",
            tuple(record[key] for key in (
                "refund_id", "invoice_id", "amount", "reason", "created_on",
                "idempotency_key",
            )),
        )

    def refund_transaction(self):
        """Serialize balance checks with writes, including across connections."""
        from contextlib import contextmanager

        @contextmanager
        def transaction():
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.connection.commit()
            except BaseException:
                self.connection.rollback()
                raise

        return transaction()
