- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_configure_refreshes_owned_fields_and_drops_unallowlisted_fields`, `tests/test_claude_desktop.py::test_configure_rebuilds_owned_profile_fields_without_records`
- kind: change detector
- PR: #2424

The tests now reflect the explicit preference allowlist: known local preferences survive only
within their ownership scope, while unknown and legacy workspace-specific fields are removed.
