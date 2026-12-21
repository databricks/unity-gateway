- date: 2026-12-17
- test: `tests/test_cloud.py::test_bare_resume_falls_back_to_latest_existing_shortcut`
- kind: caught regression
- PR: #2487

An empty live picker hid the previous local shortcut. Bare resume now reopens the newest
valid shortcut for the selected workspace, profile and directory.
