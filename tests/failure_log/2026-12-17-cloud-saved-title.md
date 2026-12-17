- date: 2026-12-17
- test: `tests/test_cloud.py::test_bookmark_only_saves_exact_session_metadata[claude]`
- kind: caught regression
- PR: #0

The title reader recognized the compact Claude JSONL format observed in staging
but ignored a title with spaces after the JSON field separator. Allow whitespace
while still excluding ordinary conversation entries.

Replace #0 when opening the PR.
