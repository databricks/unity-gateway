- date: 2026-12-24
- test: `tests/test_integration_contract.py::test_codex_desktop_macos_ci_is_blocking_and_installs_a_pinned_app`
- kind: change detector
- PR: #2683

Adding a read-only usage-schema query case to the existing macOS routing lane
correctly changed its collected cases. The pinned-lane and latest-app collection
contracts initially failed because their expected sets omitted that case.

Both sets now include the new metadata case and preserve every existing native
case. No markers, coverage gates or production behavior were removed. The query
uses the existing CI credential and WHERE false; actual usage correlation and
both native journeys remain separate acceptance requirements.
