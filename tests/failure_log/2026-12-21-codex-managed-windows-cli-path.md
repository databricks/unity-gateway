- date: 2026-12-21
- test: `tests/test_codex_managed_routing.py::test_dispatch_uses_fixed_cli_and_launch_data`
- kind: test bug
- PR: #2611

The executable path assertion assumed POSIX separators. It now uses the platform path representation.
