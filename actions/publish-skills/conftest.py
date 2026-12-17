"""Load shared CI retry reporting without the application's test fixtures."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["tests.retry_budget"]
