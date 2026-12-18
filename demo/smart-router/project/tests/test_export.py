import csv
import io
import json
import tempfile
import unittest
from pathlib import Path

from tinyledger.export import EXPORT_COLUMNS, render_records, write_export
from tinyledger.reports import invoice_rows
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.store = LedgerStore()
        self.addCleanup(self.store.close)
        seed_demo(self.store)
        self.rows = invoice_rows(self.store)

    def test_csv_and_json_have_same_records(self):
        csv_rows = list(csv.DictReader(io.StringIO(render_records(self.rows, "csv"))))
        json_rows = json.loads(render_records(self.rows, "json"))
        self.assertEqual(len(csv_rows), 3)
        self.assertEqual(csv_rows[0]["total"], str(json_rows[0]["total"]))
        self.assertEqual(list(csv_rows[0]), list(EXPORT_COLUMNS))

    def test_empty_formats_keep_schema(self):
        self.assertEqual(render_records([], "json"), "[]\n")
        self.assertEqual(render_records([], "csv"), ",".join(EXPORT_COLUMNS) + "\n")

    def test_invalid_format_does_not_replace_existing_destination(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "existing.csv"
            path.write_text("keep", encoding="utf-8")
            with self.assertRaises(ValueError):
                write_export(self.rows, path, "unknown")
            self.assertEqual(path.read_text(), "keep")
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_export_creates_parent_and_replaces_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "nested" / "ledger.json"
            self.assertEqual(write_export(iter(self.rows), path, "json"), 3)
            self.assertEqual(len(json.loads(path.read_text())), 3)
            self.assertEqual(list(path.parent.iterdir()), [path])
