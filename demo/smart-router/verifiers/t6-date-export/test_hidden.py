import unittest, tempfile, json, csv
from pathlib import Path
from tinyledger.cli import main


class DateTests(unittest.TestCase):
    def test_dates(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "out"
            cmd = ["export", "--output", str(p)]
            for fmt in ("csv", "json"):
                for flags, want in [
                    (["--from-date", "2025-02-01"], ["inv_002", "inv_003"]),
                    (["--to-date", "2025-02-01", "--status", "open"], ["inv_002"]),
                    (["--from-date", "2025-02-01", "--to-date", "2025-02-01"], ["inv_002"]),
                ]:
                    self.assertEqual(main(cmd + ["--format", fmt] + flags), 0)
                    records = (
                        json.loads(p.read_text())
                        if fmt == "json"
                        else csv.DictReader(p.read_text().splitlines())
                    )
                    self.assertEqual([r["invoice_id"] for r in records], want)
            old = p.read_bytes()
            self.assertEqual(
                main(cmd + ["--from-date", "2025-03-10", "--to-date", "2025-02-01"]), 1
            )
            self.assertEqual(p.read_bytes(), old)
