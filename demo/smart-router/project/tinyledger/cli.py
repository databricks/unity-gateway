"""Local billing commands. Library entry point: main(argv) -> exit status."""

import argparse
import json
import sqlite3
import sys
from datetime import date

from .config import load_settings
from .export import write_export
from .refunds import issue_refund
from .reports import aging_report, invoice_rows, revenue_summary
from .retry import RetryPolicy, run_with_retry
from .seed import seed_demo
from .storage import LedgerStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tinyledger")
    parser.add_argument("--config", help="INI configuration file")
    parser.add_argument("--database", default=":memory:", help="SQLite ledger path")
    parser.add_argument("--retry-max-attempts", type=int, default=None)
    commands = parser.add_subparsers(dest="command", required=True)

    export = commands.add_parser("export", help="export invoice records")
    export.add_argument("--output", required=True, help="destination path")
    export.add_argument("--format", choices=("csv", "json"), default=None)
    export.add_argument("--customer-id")
    export.add_argument("--status", choices=("draft", "open", "paid", "void"))
    export.add_argument("--include-void", action="store_true", default=None)

    report = commands.add_parser("report", help="print a JSON report")
    report.add_argument("kind", choices=("revenue", "aging"))
    report.add_argument("--as-of", type=date.fromisoformat)

    refund = commands.add_parser("refund", help="refund a paid invoice")
    refund.add_argument("invoice_id")
    refund.add_argument("--amount", type=int, required=True, help="integer minor units")
    refund.add_argument("--reason", required=True)
    refund.add_argument("--idempotency-key", required=True)
    refund.add_argument("--on", type=date.fromisoformat, required=True)
    return parser


def _open_store(database: str) -> LedgerStore:
    store = LedgerStore(database)
    if database == ":memory:":
        seed_demo(store)
    return store


def _export(args, store: LedgerStore, settings) -> int:
    records = invoice_rows(
        store, customer_id=args.customer_id, status=args.status,
        include_void=settings.get("export.include_void"),
    )
    count = write_export(records, args.output, settings.get("export.format"))
    print(f"wrote {count} records to {args.output}")
    return 0


def _report(args, store: LedgerStore) -> int:
    if args.kind == "aging":
        if args.as_of is None:
            raise ValueError("aging report requires --as-of YYYY-MM-DD")
        data = aging_report(store, args.as_of)
    else:
        data = revenue_summary(store)
    print(json.dumps(data, sort_keys=True))
    return 0


def _refund(args, store: LedgerStore) -> int:
    result = issue_refund(
        store, args.invoice_id, args.amount, args.reason,
        args.idempotency_key, clock=lambda: args.on,
    )
    print(json.dumps(result, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    overrides = {"retry.max_attempts": args.retry_max_attempts}
    if args.command == "export":
        overrides["export.format"] = args.format
        overrides["export.include_void"] = args.include_void
    try:
        settings = load_settings(args.config, cli_overrides=overrides)
        policy = RetryPolicy.from_settings(settings)
        with run_with_retry(lambda: _open_store(args.database), policy) as store:
            if args.command == "export":
                return _export(args, store, settings)
            if args.command == "report":
                return _report(args, store)
            return _refund(args, store)
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        print(f"tinyledger: {exc}", file=sys.stderr)
        return 1
