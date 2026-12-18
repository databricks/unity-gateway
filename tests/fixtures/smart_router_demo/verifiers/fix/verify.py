"""Independent fixture oracle; no gateway or agent required."""

import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--workdir", type=Path, required=True)
parser.add_argument("--original", type=Path, required=True)
args = parser.parse_args()
passed = "return 42" in (args.workdir / "answer.py").read_text()
print(
    json.dumps(
        {
            "task": "fix",
            "passed": passed,
            "checks": [{"name": "answer is 42", "ok": passed, "detail": "independent file check"}],
        }
    )
)
raise SystemExit(0 if passed else 1)
