- date: 2026-12-18
- test: `tests/test_cloud.py::test_explicit_native_resume_claims_the_conversation`
- kind: caught regression
- PR: #2491

An explicit Codex resume ID was forwarded to the agent but not used to claim its terminal.
UG now uses that ID for the same per-conversation claim used by the saved-session picker.
