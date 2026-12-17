- date: 2026-12-17
- test: `tests/test_cloud.py::test_explicit_cloud_resume_reuses_previous_session_without_creation[codex]`
- kind: caught regression
- PR: #0

An early version used any UUID from a local Codex shortcut as a native conversation ID.
Only the remote bookmark obtains that ID from Codex. Limit exact resume to those
records and keep `resume --last` for the existing explicit shortcut.

Replace #0 when opening the PR.
