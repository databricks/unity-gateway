import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tinyledger.cli import main


class DryRunTests(unittest.TestCase):
    def invoke(self, arguments):
        output = io.StringIO()
        # Keep ambient configuration out of the fixture's expected count.
        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(output):
            code = main(arguments)
        return code, output.getvalue()

    def test_dry_run_never_creates_parent_directories(self):
        for format_name in ("csv", "json"):
            with self.subTest(format=format_name), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "absent" / "out"
                code, output = self.invoke([
                    "export", "--dry-run", "--format", format_name, "--output", str(path),
                ])
                self.assertEqual(code, 0)
                self.assertEqual(output, f"would write 3 records to {path}\n")
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_existing_output_and_filtered_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out.json"
            path.write_text("untouched", encoding="utf-8")
            code, output = self.invoke([
                "export", "--format", "json", "--dry-run", "--status", "paid",
                "--output", str(path),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(output, f"would write 1 records to {path}\n")
            self.assertEqual(path.read_text(), "untouched")
            code, output = self.invoke([
                "export", "--dry-run", "--customer-id", "missing", "--output", str(path),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(output, f"would write 0 records to {path}\n")
