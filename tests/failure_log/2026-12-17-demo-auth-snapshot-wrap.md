- date: 2026-12-17
- test: `tests/test_smart_router_demo_auth_ui.py::test_compact_diagnostic_snapshots`
- kind: caught regression
- PR: pending

Human diagnostics were a wide detail table and intentional Click exit codes were caught as RuntimeError, producing Error: 1. Compact wrapped text now has fixed-width snapshots, the full table is opt-in, and expected nonzero exits are quiet after the verdict.
