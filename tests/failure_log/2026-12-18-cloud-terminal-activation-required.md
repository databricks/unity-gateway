- date: 2026-12-18
- test: `tests/test_cloud.py::test_cloud_without_live_terminal_warns_and_runs_the_original_terminal[unwritable-state]`
- kind: change detector
- PR: #2491

A launch now refuses when it cannot publish its terminal attempt, rather than risking a later
resume treating an older exit record as proof the new agent ended.
