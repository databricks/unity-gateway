- date: 2026-12-17
- test: `tests/test_cloud.py::test_bookmark_hooks_are_scoped_to_a_persistent_cloud_terminal`
- kind: caught regression
- PR: #2491

A nested agent inherited the outer terminal's launch marker and installed a second writer.
The outer launch consumes the marker and passes the record location only as hook context.
