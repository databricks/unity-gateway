- date: 2026-12-21
- test: `tests/test_codex_managed_routing.py::test_hook_runtime_rejects_unprotected_file`
- kind: test bug
- PR: #2611

The unsafe-runtime assertion expected a POSIX-only error. It now accepts the Windows protection error too.
