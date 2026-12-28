- date: 2026-12-28
- test: `tests/test_e2e_cuj_helpers.py::test_catalog_display_names_rejects_repeated_pages`
- kind: test bug
- PR: #2728

The test failed in `Unit tests · Windows · 39/64` on #2724, which doesn't touch it. Its last retry ended
in `IndexError: pop from empty list`. `_catalog_workspace` removed pages from the parametrized list, and
pytest reuses that list for each rerun, so no retry could pass after one failure. The helper now
consumes a copy. The cause of the first failure is unknown: the job log shows only the last attempt.
