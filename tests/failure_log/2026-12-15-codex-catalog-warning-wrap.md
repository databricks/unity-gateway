- date: 2026-12-15
- test: `tests/test_cli.py::TestCodexCallerCatalog::test_source_takes_precedence_over_caller_catalog`
- kind: test bug
- PR: #2392

The warning wrapped at the terminal width. The assertion now normalizes whitespace.
