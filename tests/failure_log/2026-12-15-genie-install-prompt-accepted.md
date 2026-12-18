- date: 2026-12-15
- test: `tests/test_genie_launch.py::test_genie_installs_when_accepted`
- kind: caught regression
- PR: #2414

The installation prompt helper was missing from the CLI imports. Importing it restores the accepted installation path.
