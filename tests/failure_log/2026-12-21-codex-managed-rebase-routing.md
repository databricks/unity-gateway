- date: 2026-12-21
- test: `tests/test_codex_admin_hooks.py::test_managed_prompt_dispatch_respects_launch_gate`
- kind: caught regression
- PR: #2495

The managed hook passed route options even when the launch disabled prompt routing. The session now records the launch gate, and managed dispatch uses it.
