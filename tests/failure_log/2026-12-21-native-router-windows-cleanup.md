- date: 2026-12-21
- test: `tests/test_native_claude_smart_router.py::test_revert_removes_only_unchanged_generated_agents`
- kind: caught regression
- PR: #2610

Windows wrote native agent definitions with CRLF endings. Revert compared the file bytes
against the digest of the original LF text and kept an unchanged file. Normalize line endings
the same way on both sides while preserving local edits.
