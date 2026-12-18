"""Stable, flat invoice exports; the destination is replaced atomically."""

import csv
import io
import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

EXPORT_COLUMNS = (
    "invoice_id", "customer_id", "customer_name", "issued_on", "due_on",
    "currency", "status", "subtotal", "discount_minor", "tax_minor",
    "total", "refunded", "net_total",
)


def normalize_records(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for record in records:
        missing = [column for column in EXPORT_COLUMNS if column not in record]
        if missing:
            raise ValueError("export record missing columns: " + ", ".join(missing))
        result.append({column: record[column] for column in EXPORT_COLUMNS})
    return result


def render_records(records: Iterable[Mapping[str, Any]], format_name: str) -> str:
    rows = normalize_records(records)
    if format_name == "json":
        return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    if format_name != "csv":
        raise ValueError(f"unsupported export format: {format_name}")
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=EXPORT_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def write_export(
    records: Iterable[Mapping[str, Any]], destination: str | Path, format_name: str
) -> int:
    rows = list(records)
    content = render_records(rows, format_name)
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", prefix=".tinyledger-",
            dir=path.parent, delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(content)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return len(rows)
