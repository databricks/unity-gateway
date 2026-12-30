- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_old_interpreter_hook_is_replaced_and_its_trust_removed`
- kind: caught regression
- PR: #2617

A real old hook stores the previous interpreter in both platform commands. Ownership reconstructed only one command, so configure rejected the hook after an interpreter change. Rebuild and compare the complete group using the old interpreter.
