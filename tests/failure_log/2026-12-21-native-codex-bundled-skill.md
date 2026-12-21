- date: 2026-12-21
- test: `tests/test_native_codex_smart_router.py::test_direct_codex_native_configuration`
- kind: test bug
- PR: #2618

An editable test environment retained a copy of the skill from an earlier
installation. The native setup test now uses the checkout's skill bundle, like
its Claude counterpart. It verifies that the installed instructions point to
the persistent configuration command.
