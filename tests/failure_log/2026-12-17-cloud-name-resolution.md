- date: 2026-12-17
- test: `tests/test_cloud.py::test_default_interactive_launch_ignores_previous_session`
- kind: caught regression
- PR: #2487

Passing the optional session name through Click metadata broke callers that resolve a
launch from the options tuple alone. The picker now reads each agent’s live terminal
title during discovery. Launches keep the existing options tuple.
