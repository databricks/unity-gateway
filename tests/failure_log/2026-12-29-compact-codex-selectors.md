- date: 2026-12-29
- test: `tests/test_compact_codex_hook.py::test_other_codex_revisions_keep_full_context`
- kind: change detector
- PR: #2787

The test discovered selectors by reflecting over module globals. It now uses the public
README revision table while retaining the unchanged-Codex-context assertion.
