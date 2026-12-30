- date: 2026-12-18
- test: `tests/test_cloud.py::test_explicit_native_resume_claims_the_conversation`
- kind: caught regression
- PR: #2491

A Codex resume with options before the native ID did not claim its conversation. UG now reads
an unambiguous positional ID after known options without treating an option value or `--last`
prompt as the ID.
