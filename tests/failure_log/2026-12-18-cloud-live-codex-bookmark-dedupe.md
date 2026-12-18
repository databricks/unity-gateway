- date: 2026-12-18
- test: `tests/test_cloud.py::test_live_codex_bookmark_hides_older_bookmarks_with_the_same_conversation`
- kind: caught regression
- PR: #2491

A fresh Codex terminal had no native ID in its terminal metadata. Hiding its bookmark by terminal
ID did not hide older bookmarks for the same conversation. Discovery now reconciles the live
terminal with its bookmark before deduplicating conversation IDs.
