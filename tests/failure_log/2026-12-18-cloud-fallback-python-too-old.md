- date: 2026-12-18
- test: `tests/test_cloud.py::test_cloud_without_live_terminal_warns_and_runs_the_original_terminal[python-too-old]`
- kind: caught regression
- PR: #2491

The fallback skipped its start record when `rm` was absent from PATH. It now only needs
`rm` if an old exit record exists.
