- date: 2026-12-15
- test: `tests/test_claude_desktop.py::test_configure_drops_stale_fields_and_omitted_headers`
- kind: change detector

The test expected a non-UG profile field named `unknown` to be deleted. Configure now refreshes
UG-owned fields and retains other profile fields, including future Claude Desktop settings.
