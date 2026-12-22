- date: 2026-12-17
- test: `tests/test_claude_header_mod.py::test_plain_launch_does_not_reorder_the_managed_file`
- kind: caught regression
- PR: #2470

A plain launch reordered admin plugins in the managed file. It now leaves their order unchanged.
