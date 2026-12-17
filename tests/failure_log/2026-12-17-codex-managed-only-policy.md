- date: 2026-12-17
- test: `tests/test_ownership.py::TestCodexParity::test_hook_lockdowns_are_reserved_while_smart_routing`
- kind: change detector
- PR: not opened

The old test required dropping `allow_managed_hooks_only` during smart routing.
Managed UG hooks now work with that stricter policy. The replacement asserts that
composition retains the administrator's policy instead of asserting its removal.
The same ownership correction retains `features.hooks=false`: administrator-managed
routing must not weaken an explicit hook-disable requirement.
