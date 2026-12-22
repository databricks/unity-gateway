- date: 2026-12-17
- test: `tests/test_claude_header_mod.py::test_admin_prepend_list_is_kept_and_revert_restores_it`
- kind: change detector
- PR: #2470

The assertion expected the recipe mod in the prepend tier; the administrator entries still remain there.
