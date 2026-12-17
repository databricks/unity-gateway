- date: 2026-12-17
- test: `tests/test_smart_router_demo_auth_ui.py::test_configure_only_cli_selector_cannot_hide_an_existing_sdk_grant`
- kind: test bug
- PR: pending

A new selector-restoration assertion omitted its os import. The import is present; the restoration assertion remains unchanged.
