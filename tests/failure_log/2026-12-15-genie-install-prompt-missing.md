- date: 2026-12-15
- test: `tests/test_genie_launch.py::test_genie_missing_binary_points_to_installation`
- kind: caught regression
- PR: #2414

The installation prompt helper was missing from the CLI imports. Importing it restores the missing-binary path.
