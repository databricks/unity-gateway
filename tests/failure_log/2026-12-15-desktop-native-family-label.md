- date: 2026-12-15
- test: `tests/test_codex_catalog.py::test_raw_native_hosted_labels_use_shared_names_without_changing_metadata`
- kind: caught regression
- PR: #2231

CI tests the merge with main, whose capability registry uses family keys. Exact membership left Kimi variants unreadable. Label normalization now recognizes hosted name prefixes independently of capability registry granularity; routing slugs and friendly labels remain intact.
