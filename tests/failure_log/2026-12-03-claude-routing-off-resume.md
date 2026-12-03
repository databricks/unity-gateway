- date: 2026-12-03
- test: `tests/native_claude/test_routing_resume.py::test_native_off_survives_resume_without_changing_new_session_defaults`
- kind: caught regression
- PR: native Claude OFF resume fix

On Claude 2.1.325, an accepted native OFF command was lost when the same conversation
restarted with fresh launch controls. The native command regression failed with routing
ON after resume. Successful native OFF commands now retain their choice by conversation
ID; ON removes it. The regression uses real native commands, persisted transcripts and
the controls CLI, with no model requests.
