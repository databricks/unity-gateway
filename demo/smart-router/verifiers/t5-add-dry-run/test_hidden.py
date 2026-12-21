import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tinyledger.cli import main
from tinyledger.models import Account
from tinyledger.seed import seed_demo
from tinyledger.storage import LedgerStore


class ExportPreviewTests(unittest.TestCase):
    def invoke(self, arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        # A developer's shell configuration is unrelated to the fixture dataset.
        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            try:
                code = main(arguments)
            except SystemExit as exc:
                self.fail(f"main raised SystemExit({exc.code}): {stderr.getvalue()}")
        return code, stdout.getvalue(), stderr.getvalue()

    def test_dry_run_does_not_create_files_or_parent_directories(self):
        for format_name in ("csv", "json"):
            for extra, count in (([], 3), (["--status", "paid"], 1),
                                 (["--customer-id", "missing"], 0),
                                 (["--customer-id", "cust_acorn", "--status", "open"], 1)):
                with self.subTest(format=format_name, extra=extra):
                    with tempfile.TemporaryDirectory() as folder:
                        path = Path(folder) / "not created" / f"out.{format_name}"
                        result = self.invoke([
                            "export", "--output", str(path), "--format", format_name,
                            "--dry-run", *extra,
                        ])
                        self.assertEqual(result, (0, f"would write {count} records to {path}\n", ""))
                        self.assertEqual(list(Path(folder).iterdir()), [])

    def test_existing_output_is_untouched_in_both_formats(self):
        for format_name in ("csv", "json"):
            with self.subTest(format=format_name), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "existing"
                path.write_bytes(b"do not replace\x00\xff")
                before = path.stat()
                result = self.invoke([
                    "export", "--format", format_name, "--dry-run", "--output", str(path),
                ])
                self.assertEqual(result, (0, f"would write 3 records to {path}\n", ""))
                self.assertEqual(path.read_bytes(), b"do not replace\x00\xff")
                self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
                self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_relative_path_is_not_normalized(self):
        with tempfile.TemporaryDirectory() as folder:
            previous = Path.cwd()
            try:
                os.chdir(folder)
                output = "./nested folder/../report.csv"
                result = self.invoke(["export", "--dry-run", "--output", output])
                self.assertEqual(result, (0, f"would write 3 records to {output}\n", ""))
                self.assertEqual(list(Path(folder).iterdir()), [])
            finally:
                os.chdir(previous)

    def test_normal_exports_still_write_complete_records(self):
        for format_name in ("csv", "json"):
            with self.subTest(format=format_name), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "nested" / "export"
                result = self.invoke([
                    "export", "--output", str(path), "--format", format_name,
                ])
                self.assertEqual(result, (0, f"wrote 3 records to {path}\n", ""))
                content = path.read_text(encoding="utf-8")
                rows = (json.loads(content) if format_name == "json"
                        else list(csv.DictReader(io.StringIO(content))))
                self.assertEqual([row["invoice_id"] for row in rows],
                                 ["inv_001", "inv_002", "inv_003"])
                self.assertEqual(int(rows[0]["total"]), 3600)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_disk_ledger_counts_are_not_hard_coded(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "ledger.db"
            with LedgerStore(database) as store:
                store.add_account(Account("empty", "No invoices"))
            path = Path(folder) / "out.json"
            result = self.invoke([
                "--database", str(database), "export", "--dry-run",
                "--format", "json", "--output", str(path),
            ])
            self.assertEqual(result, (0, f"would write 0 records to {path}\n", ""))
            self.assertFalse(path.exists())
            with LedgerStore(database) as store:
                # This fresh account cannot collide with the offline seed data.
                seed_demo(store)
                store.change_status("inv_003", "void")
            for extra, count in (([], 2), (["--include-void"], 3)):
                result = self.invoke([
                    "--database", str(database), "export", "--dry-run", "--output", str(path),
                    *extra,
                ])
                self.assertEqual(result, (0, f"would write {count} records to {path}\n", ""))
                self.assertFalse(path.exists())
