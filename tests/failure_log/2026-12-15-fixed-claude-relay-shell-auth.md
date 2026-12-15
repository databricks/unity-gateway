- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_fixed_relay_rejects_shell_auth_before_login_or_service_registration`
- kind: caught regression
- PR: #2420

The fixed shared relay inherited no shell-only Databricks bearer override, so it could fail or authenticate from the saved profile as a different principal. Managed launch now rejects nonempty shell auth overrides before login or listener registration, while allowing a `--use-pat` bearer that matches its saved profile. Unmanaged relays keep their existing external bearer support.
