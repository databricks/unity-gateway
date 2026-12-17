- date: 2026-12-17
- test: `tests/test_agent_codex.py::TestCodexAppCatalog::test_desktop_lookup_failure_does_not_block_cli_configure`
- kind: caught regression
- PR: #2478

A failed lookup for Desktop's discovered models aborted CLI configuration. Only a
required CLI catalog still makes the lookup failure fatal.
