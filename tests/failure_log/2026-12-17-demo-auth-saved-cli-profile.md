- date: 2026-12-17
- test: `tests/test_smart_router_demo_auth_ui.py::test_named_cli_profile_and_bare_host_match_installed_auth_helper`
- kind: caught regression
- PR: pending

Saved custom CLI profiles were incorrectly treated as SDK-cache auth after the configure-only selector was gone. Diagnostics also passed a workspace selector in the OAuth host. Shared launch/auth code now honors the saved named CLI backend and uses the bare host, preserving workspace selection separately.
