- date: 2026-12-29
- test: `tests/test_compact_codex_hook.py::test_other_codex_revisions_keep_full_context`
- kind: change detector
- PR: #2787

The test depended on the README table's formatting and could miss undocumented selectors.
It now checks every selector from the public revision listing.
