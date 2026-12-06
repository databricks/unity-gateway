"""Contract for the one-file-per-entry test failure log."""

import re
from pathlib import Path

import pytest

from tests.owners import TestOwner

LOG = Path(__file__).resolve().parent / "failure_log"
KINDS = {
    "caught regression",
    "change detector",
    "test bug",
    "pending investigation",
    "third-party app defect",
    "provider response / adapter defect",
}
HEADER = re.compile(
    r"- date: (?P<date>\d{4}-\d{2}-\d{2})\n- test: .+\n- kind: (?P<kind>.+)\n- PR: #\d+\n\n\S"
)


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
def test_every_failure_log_entry_is_its_own_well_formed_file():
    entries = sorted(p for p in LOG.glob("*.md") if p.name != "README.md")
    assert entries
    assert all(p.suffix == ".md" for p in LOG.iterdir())
    for entry in entries:
        match = HEADER.match(entry.read_text(encoding="utf-8"))
        assert match, f"{entry.name} does not start with the fields in failure_log/README.md"
        assert match["kind"] in KINDS, f"{entry.name}: unknown kind {match['kind']!r}"
        assert re.fullmatch(rf"{match['date']}-[a-z0-9-]+\.md", entry.name), entry.name
