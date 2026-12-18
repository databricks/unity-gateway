- date: 2026-12-18
- test: `tests/test_cloud.py::test_a_title_missing_from_the_index_keeps_the_last_saved_one`
- kind: caught regression
- PR: #2491

A bookmark written before the agent's title entry existed, or after the index no longer matched,
replaced a good saved title with an empty one. The hook keeps the last title it saved for the
terminal when the index has none.
