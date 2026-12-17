- date: 2026-12-17
- test: `tests/test_cloud.py::test_default_interactive_launch_ignores_previous_session`
- kind: caught regression
- PR: pending

Passing the optional session name through Click metadata broke callers that resolve a
launch from the options tuple alone. The name now travels with the other launch options
and defaults to absent for callers using the existing tuple.
