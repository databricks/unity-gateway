- date: 2026-12-24
- test: `tests/test_codex_desktop_controls.py::test_public_launch_uses_installed_adapter_and_scoped_environment`
- kind: test bug
- PR: not published

Initial new launcher test invented a `both` saved configuration scope, which the
repository does not support. Removed that unrelated parameter. Launcher coverage
checks the public command on macOS and Windows with isolated executable paths and
restoration of its process-only environment. Existing configure tests retain their
bare, global and user scope coverage.
