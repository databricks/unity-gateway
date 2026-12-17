- date: 2026-12-09
- test: `tests/test_integration_runner.py::test_selected_test_ids_reads_repo_relative_ids`
- kind: test bug
- PR: #2244

On Windows the expected ids joined the suite path with `/` while `selected_test_ids` resolves
paths with the native separator. The expected ids are now built with `Path` joins.
