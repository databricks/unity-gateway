- date: 2026-12-17
- test: `tests/test_claude_header_mod.py::test_configure_installs_and_enables_mod_then_stays_put`
- kind: change detector
- PR: #2470

The assertion expected the recipe mod in the prepend tier; it now checks the append tier.
