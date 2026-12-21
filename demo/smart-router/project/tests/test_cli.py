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


class CliTests(unittest.TestCase):
    def invoke(self, arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        # Ambient developer settings must not change these offline fixtures.
        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = main(arguments)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_export_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "invoices.csv"
            code, stdout, stderr = self.invoke(["export", "--output", str(path)])
            self.assertEqual((code, stderr), (0, ""))
            self.assertEqual(stdout, f"wrote 3 records to {path}\n")
            self.assertEqual(len(list(csv.DictReader(io.StringIO(path.read_text())))), 3)

    def test_export_json_and_filter(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "invoices.json"
            code, _, _ = self.invoke(["export", "--format", "json", "--status", "paid",
                                      "--output", str(path)])
            self.assertEqual(code, 0)
            self.assertEqual([row["invoice_id"] for row in json.loads(path.read_text())],
                             ["inv_001"])

    def test_config_export_format_and_cli_override(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "settings.ini"
            config.write_text("[export]\nformat = json\n", encoding="utf-8")
            path = Path(folder) / "out"
            code, _, _ = self.invoke(["--config", str(config), "export", "--output", str(path)])
            self.assertEqual(code, 0)
            self.assertIsInstance(json.loads(path.read_text()), list)
            code, _, _ = self.invoke(["--config", str(config), "export", "--format", "csv",
                                      "--output", str(path)])
            self.assertEqual(code, 0)
            self.assertTrue(path.read_text().startswith("invoice_id,"))

    def test_report(self):
        code, stdout, stderr = self.invoke(["report", "revenue"])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)[0]["net"], 3600)

    def test_aging_requires_explicit_date(self):
        code, _, stderr = self.invoke(["report", "aging"])
        self.assertEqual(code, 1)
        self.assertIn("--as-of", stderr)
        code, stdout, _ = self.invoke(["report", "aging", "--as-of", "2025-04-01"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(stdout)), 2)

    def test_refund(self):
        code, stdout, stderr = self.invoke([
            "refund", "inv_001", "--amount", "500", "--reason", "credit",
            "--idempotency-key", "cli", "--on", "2025-04-01",
        ])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["amount"], 500)

    def test_missing_config_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            code, stdout, stderr = self.invoke(["--config", str(Path(folder) / "missing"),
                                                "report", "revenue"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("tinyledger:", stderr)
