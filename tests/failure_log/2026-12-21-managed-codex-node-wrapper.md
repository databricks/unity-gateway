- date: 2026-12-21
- test: `tests/test_codex_managed_routing.py::test_hook_requires_bound_codex_ancestry`
- kind: caught regression
- PR: #2495

A UG-launched Node wrapper spawned Codex as a grandchild, so managed hooks rejected the
session. Accept the bound launcher as the Node wrapper's parent.
